from datetime import datetime, timedelta

import pytest
from conftest import NOW
from fake_discord import BRIEFING_CHANNEL, GUILD_ID, FakeDiscord
from test_hot import SOURCES, stored

from newsbot.briefing import (
    REBRIEF_BLOCK_DAYS,
    SECTIONS_BY_KEY,
    card_text,
    compose,
    is_due,
    post_briefing,
    thread_name,
)
from newsbot.discord_api import DiscordError
from newsbot.hot import build_stories
from newsbot.models import NEUTRAL_INTEREST, Article, Score, Tag
from newsbot.store import BriefingItem, Store
from newsbot.timeutil import vn_day


def make_stories(specs):
    """Each spec is (story key, country, category, importance, feeds[, interest])."""
    articles = []
    for key, country, category, importance, outlets, *rest in specs:
        interest = rest[0] if rest else NEUTRAL_INTEREST
        for source_id in outlets:
            article = stored(key, source_id, importance)
            tag = Tag(category, country, 3, f"{key} summary", key, "m", interest)
            articles.append(type(article)(article.id, article.article, tag, article.score))
    return build_stories(articles, SOURCES)


def test_compose_places_each_story_once_in_priority_order() -> None:
    stories = make_stories(
        [
            ("vn-hot", "VN", "finance", 3.0, ["tuoitre", "dantri", "cafef"]),  # hotness 4.0
            ("vn-minor", "VN", "society", 2.0, ["tuoitre"]),  # hotness 2.0: too weak for hot
            ("world-hot", "US", "politics", 4.2, ["tuoitre"]),
            ("vn-finance", "VN", "finance", 2.5, ["cafef"]),
            ("gadget", "XX", "tech", 2.2, ["tuoitre"]),
            ("trivial-game", "JP", "games", 1.5, ["tuoitre"]),  # below the topic floor
        ]
    )
    placed = [(item.section, item.story_key) for item in compose(stories)]
    assert placed == [
        ("hot-vn", "vn-hot"),
        ("hot-world", "world-hot"),
        ("finance", "vn-finance"),
        ("tech", "gadget"),
    ]
    assert [item.position for item in compose(stories)] == [0, 1, 2, 3]


def test_interest_reorders_a_section_but_cannot_override_importance() -> None:
    placed = compose(
        make_stories(
            [
                ("dull", "XX", "tech", 2.6, ["tuoitre"], 1),  # relevance 2.1
                ("loved", "XX", "tech", 2.4, ["tuoitre"], 5),  # relevance 2.9
            ]
        )
    )
    assert [item.story_key for item in placed] == ["loved", "dull"]

    # Each story moves at most ±0.5, so a story 1.4 more important still leads its
    # section even when the reader has shown no interest in it at all.
    placed = compose(
        make_stories(
            [
                ("big", "XX", "tech", 3.4, ["tuoitre"], 1),  # relevance 2.9
                ("loved", "XX", "tech", 2.0, ["tuoitre"], 5),  # relevance 2.5
            ]
        )
    )
    assert [(item.section, item.story_key) for item in placed] == [
        ("tech", "big"),
        ("tech", "loved"),
    ]


def test_day_and_thread_name_use_vietnam_time() -> None:
    late_utc = NOW.replace(hour=20)  # 03:00 the next day in GMT+7
    assert vn_day(late_utc) == "2026-09-23"
    items = [BriefingItem(0, "games", "k", 1), BriefingItem(1, "games", "j", 2)]
    assert (
        thread_name(SECTIONS_BY_KEY["games"], items, late_utc)
        == "🎮 Games · 2 stories · Wed 23/09/2026"
    )


@pytest.mark.parametrize(
    ("utc", "due"),
    [
        ((17, 0), False),  # midnight in GMT+7: a new day, too early for its briefing
        ((23, 49), False),
        ((23, 50), True),  # 06:50 in GMT+7
        ((15, 0), True),  # 22:00: a day whose morning runs never came still gets one
    ],
)
def test_briefing_is_due_from_ten_to_seven_vietnam_time(utc: tuple[int, int], due: bool) -> None:
    hour, minute = utc
    assert is_due(NOW.replace(hour=hour, minute=minute)) is due


def seed(store: Store, at: datetime = NOW, prefix: str = "") -> None:
    """One day's articles.

    Call it again with a later `at` for a second day. `prefix` changes the story keys,
    which is what a genuinely new day looks like: new events, not the same ones again.
    """
    specs = [
        ("gold-record", "VN", "finance", 3.2, ["vnexpress-moinhat", "tuoitre", "cafef"]),
        ("fed-cut", "US", "finance", 4.0, ["tuoitre"]),
        ("new-phone", "CN", "tech", 2.5, ["dantri"]),
    ]
    day = vn_day(at)
    specs = [(prefix + key, *rest) for key, *rest in specs]
    for key, _country, _category, _importance, sources in specs:
        for source_id in sources:
            store.add_new(
                [
                    Article(
                        url=f"https://{source_id}.example/{day}/{key}",
                        url_key=f"{source_id}.example/{day}/{key}",
                        source_id=source_id,
                        region="vn",
                        topic="general",
                        lang="vi",
                        title=f"[{key}] *headline* from {source_id}",
                        blurb="",
                        image_url=None,
                        published_at=at - timedelta(hours=2),
                    )
                ],
                at,
            )
    for article in store.recent_articles(at - timedelta(hours=3)):
        key = article.article.url.rsplit("/", 1)[-1]
        country, category, importance = next(
            (c, cat, imp) for k, c, cat, imp, _ in specs if k == key
        )
        store.save_tags({article.id: Tag(category, country, 3, f"{key} summary.", key, "m")}, at)
        store.save_score(article.id, Score(importance, 0.8, category, 0.9, 0.5), at)


def threads(fake: FakeDiscord) -> dict[str, str]:
    """Thread name -> starter message id, which for a forum post is the thread id."""
    return {name: thread_id for thread_id, name in fake.threads.items()}


async def test_posts_one_forum_post_per_section(store: Store) -> None:
    seed(store)
    fake = FakeDiscord()
    http, bot = fake.bot()
    async with http:
        result = await post_briefing(store, bot, BRIEFING_CHANNEL, list(SOURCES.values()), NOW)

    assert result == "posted briefing for 2026-09-22: 3 stories in 3 posts"
    assert set(threads(fake)) == {
        "🔥 Hot in Vietnam · 1 stories · Tue 22/09/2026",
        "🌏 Hot around the world · 1 stories · Tue 22/09/2026",
        "💻 Tech & science · 1 stories · Tue 22/09/2026",
    }

    starter_id = threads(fake)["🔥 Hot in Vietnam · 1 stories · Tue 22/09/2026"]
    card, header, story, summary = fake.in_thread(starter_id)
    # The forum list previews a post's first message, and the post lives for good, so that
    # message describes the post rather than its first day. A masked link shows there as text.
    assert card["content"] == card_text(SECTIONS_BY_KEY["hot-vn"])
    assert "22/09" not in card["content"] and "](" not in card["content"]
    assert header["content"].startswith(
        f"**🔥 Hot in Vietnam · Tuesday 22/09/2026**\n"
        f"1 stories from the 24 hours up to <t:{int(NOW.timestamp())}:t>."
    )
    assert story["embeds"][0]["url"] == "https://vnexpress-moinhat.example/2026-09-22/gold-record"
    assert summary["content"] == "## 📋 In this post"

    # The list jumps to the story message in the same post.
    story_id = next(i for i, m in fake.messages.items() if m is story)
    summary_text = summary["embeds"][0]["description"]
    assert f"https://discord.com/channels/{GUILD_ID}/{starter_id}/{story_id}" in summary_text
    # Headline brackets and markdown cannot break the links.
    assert "[(gold-record) \\*headline\\*" in summary_text
    # The day's header now links down to the list.
    header_id = next(i for i, m in fake.messages.items() if m is header)
    assert "Jump to the list" in fake.messages[header_id]["content"]


async def test_a_post_from_before_the_card_gets_one(store: Store) -> None:
    # Production, 2026-12-08: the forum list still previewed 23/09's header and its raw link.
    seed(store)
    fake = FakeDiscord()
    http, bot = fake.bot()
    async with http:
        old = await bot.start_post(
            BRIEFING_CHANNEL,
            name="🔥 Hot in Vietnam · 1 stories · Wed 23/09/2026",
            content="**🔥 Hot in Vietnam · Wednesday 23/09/2026**\n📋 [Jump to the list](x)",
        )
        store.set_section_thread("hot-vn", old.channel_id, NOW)
        await post_briefing(store, bot, BRIEFING_CHANNEL, list(SOURCES.values()), NOW)

    assert fake.messages[old.channel_id]["content"] == card_text(SECTIONS_BY_KEY["hot-vn"])
    assert fake.threads[old.channel_id] == "🔥 Hot in Vietnam · 1 stories · Tue 22/09/2026"


async def test_second_run_the_same_day_posts_nothing(store: Store) -> None:
    seed(store)
    fake = FakeDiscord()
    http, bot = fake.bot()
    async with http:
        await post_briefing(store, bot, BRIEFING_CHANNEL, list(SOURCES.values()), NOW)
        sent = len(fake.messages)
        result = await post_briefing(store, bot, BRIEFING_CHANNEL, list(SOURCES.values()), NOW)

    assert result == "briefing for 2026-09-22 already posted"
    assert len(fake.messages) == sent


async def test_crashed_run_resumes_without_duplicates(store: Store) -> None:
    seed(store)
    fake = FakeDiscord()
    fake.fail_after = 2  # the first post and one message get through
    http, bot = fake.bot()
    async with http:
        with pytest.raises(DiscordError):
            await post_briefing(store, bot, BRIEFING_CHANNEL, list(SOURCES.values()), NOW)
        fake.fail_after = None
        await post_briefing(store, bot, BRIEFING_CHANNEL, list(SOURCES.values()), NOW)

    assert len(threads(fake)) == 3  # one post per section, none duplicated
    story_urls = [
        m["embeds"][0]["url"]
        for m in fake.messages.values()
        if m.get("embeds") and "url" in m["embeds"][0]
    ]
    assert len(story_urls) == len(set(story_urls)) == 3


async def test_nothing_to_post(store: Store) -> None:
    fake = FakeDiscord()
    http, bot = fake.bot()
    async with http:
        assert await post_briefing(store, bot, BRIEFING_CHANNEL, [], NOW) == "no stories to post"
    assert fake.messages == {}


async def test_the_next_day_reuses_the_same_posts(store: Store) -> None:
    seed(store)
    fake = FakeDiscord()
    http, bot = fake.bot()
    tomorrow = NOW + timedelta(days=1)
    async with http:
        await post_briefing(store, bot, BRIEFING_CHANNEL, list(SOURCES.values()), NOW)
        first = dict(fake.threads)
        seed(store, tomorrow, prefix="day2-")
        result = await post_briefing(store, bot, BRIEFING_CHANNEL, list(SOURCES.values()), tomorrow)

    assert result.startswith("posted briefing for 2026-09-23")
    # Three posts, still the same three threads, retitled with the new day.
    assert set(fake.threads) == set(first)
    assert set(fake.threads.values()) == {
        "🔥 Hot in Vietnam · 1 stories · Wed 23/09/2026",
        "🌏 Hot around the world · 1 stories · Wed 23/09/2026",
        "💻 Tech & science · 1 stories · Wed 23/09/2026",
    }
    # Each thread now holds the card and two days of header, story and list.
    thread_id = next(iter(first))
    assert len(fake.in_thread(thread_id)) == 7


async def test_a_stale_title_does_not_sink_the_briefing(store: Store) -> None:
    seed(store)
    fake = FakeDiscord()
    http, bot = fake.bot()
    async with http:
        await post_briefing(store, bot, BRIEFING_CHANNEL, list(SOURCES.values()), NOW)
        fake.refuse_renames = True
        seed(store, NOW + timedelta(days=1), prefix="day2-")
        result = await post_briefing(
            store, bot, BRIEFING_CHANNEL, list(SOURCES.values()), NOW + timedelta(days=1)
        )

    assert result.startswith("posted briefing for 2026-09-23")
    assert all("Tue 22/09/2026" in name for name in fake.threads.values())  # titles unchanged


async def test_a_story_is_not_briefed_twice(store: Store) -> None:
    seed(store)
    fake = FakeDiscord()
    http, bot = fake.bot()
    tomorrow = NOW + timedelta(days=1)
    async with http:
        await post_briefing(store, bot, BRIEFING_CHANNEL, list(SOURCES.values()), NOW)
        sent = len(fake.messages)
        # The same events, still inside tomorrow's 24 hour window, with fresh articles.
        seed(store, tomorrow)
        result = await post_briefing(store, bot, BRIEFING_CHANNEL, list(SOURCES.values()), tomorrow)

    assert result == "no stories to post"
    assert len(fake.messages) == sent


async def test_a_story_can_return_once_the_block_expires(store: Store) -> None:
    seed(store)
    fake = FakeDiscord()
    http, bot = fake.bot()
    later = NOW + timedelta(days=REBRIEF_BLOCK_DAYS + 1)
    async with http:
        await post_briefing(store, bot, BRIEFING_CHANNEL, list(SOURCES.values()), NOW)
        seed(store, later)
        result = await post_briefing(store, bot, BRIEFING_CHANNEL, list(SOURCES.values()), later)

    assert result.startswith("posted briefing")
