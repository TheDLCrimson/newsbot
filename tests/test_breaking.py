from datetime import timedelta

from conftest import NOW
from fake_discord import BREAKING_CHANNEL, FakeDiscord
from test_hot import SOURCES
from test_pipeline import add_articles

from newsbot import breaking
from newsbot.config import BreakingRules
from newsbot.models import Score, Tag
from newsbot.store import Store

SOURCE_LIST = list(SOURCES.values())


def cover(store: Store, outlets: tuple[str, ...], at=NOW) -> None:
    """The same event reported by each outlet."""
    ids = []
    for source_id in outlets:
        ids += add_articles(store, 1, source_id)[-1:]
    for article_id in ids:
        store.save_tags({article_id: Tag("world", "US", 3, "Big event.", "big-event", "m")}, at)
        store.save_score(article_id, Score(3.2, 0.8, "world", 0.9, 0.4), at)


def test_dry_run_records_each_story_once(store: Store) -> None:
    cover(store, ("tuoitre", "dantri", "cafef"))
    found = breaking.candidates(store, SOURCE_LIST, BreakingRules(), NOW, "dry-run")
    breaking.record_dry_run(store, found, NOW)

    assert [(c.story.key, c.reason) for c in found] == [("big-event", "3 outlets")]
    later = NOW + timedelta(hours=1)
    assert breaking.candidates(store, SOURCE_LIST, BreakingRules(), later, "dry-run") == []
    # Dry-run history does not block live posting.
    assert breaking.candidates(store, SOURCE_LIST, BreakingRules(), later, "live")


async def test_live_posts_then_updates_when_coverage_grows(store: Store) -> None:
    cover(store, ("tuoitre", "dantri", "cafef"))
    fake = FakeDiscord()
    http, bot = fake.bot()
    async with http:
        found = breaking.candidates(store, SOURCE_LIST, BreakingRules(), NOW, "live")
        posted = await breaking.announce(store, bot, BREAKING_CHANNEL, SOURCE_LIST, found, NOW)
        assert await breaking.refresh(store, bot, BREAKING_CHANNEL, SOURCE_LIST, NOW) == 0

        # A fourth outlet picks the story up an hour later.
        cover(store, ("vnexpress-moinhat",))
        later = NOW + timedelta(hours=1)
        assert breaking.candidates(store, SOURCE_LIST, BreakingRules(), later, "live") == []
        assert await breaking.refresh(store, bot, BREAKING_CHANNEL, SOURCE_LIST, later) == 1

    assert len(posted) == 1
    [message] = fake.messages.values()
    assert message["content"] == "🚨 **Breaking** · covered by 4 outlets"
    assert message["allowed_mentions"] == {"parse": []}
    [decision] = store.breaking_decisions("live", NOW - timedelta(hours=1))
    assert decision.outlets == 4
    assert decision.message_id is not None


async def test_failed_post_is_retried_next_run(store: Store) -> None:
    cover(store, ("tuoitre", "dantri", "cafef"))
    fake = FakeDiscord()
    fake.fail_after = 0
    http, bot = fake.bot()
    async with http:
        found = breaking.candidates(store, SOURCE_LIST, BreakingRules(), NOW, "live")
        assert await breaking.announce(store, bot, BREAKING_CHANNEL, SOURCE_LIST, found, NOW) == []

        fake.fail_after = None
        later = NOW + timedelta(minutes=30)
        found = breaking.candidates(store, SOURCE_LIST, BreakingRules(), later, "live")
        posted = await breaking.announce(store, bot, BREAKING_CHANNEL, SOURCE_LIST, found, later)
        assert len(posted) == 1
