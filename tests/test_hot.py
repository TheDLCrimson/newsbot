from datetime import timedelta

import pytest
from conftest import NOW

from newsbot.config import BreakingRules, Source
from newsbot.hot import breaking_reason, build_stories, find_breaking
from newsbot.models import Article, Score, StoredArticle, Tag


def source(source_id: str, outlet: str | None = None, editor_pick: bool = False) -> Source:
    return Source(
        id=source_id,
        name=source_id,
        url=f"https://{source_id}.example/rss",
        region="vn",
        topic="general",
        lang="vi",
        outlet=outlet,
        editor_pick=editor_pick,
    )


SOURCES = {
    s.id: s
    for s in [
        source("vnexpress-moinhat", outlet="vnexpress"),
        source("vnexpress-noibat", outlet="vnexpress", editor_pick=True),
        source("vnexpress-kinhdoanh", outlet="vnexpress"),
        source("tuoitre"),
        source("dantri"),
        source("cafef"),
    ]
}
RULES = BreakingRules()
_ids = iter(range(1, 10_000))


def stored(
    story: str,
    source_id: str,
    importance: float | None = 2.0,
    text_importance: int = 2,
    hours_ago: float = 1,
    breaking: float = 0.6,
    lang: str = "vi",
    country: str = "VN",
) -> StoredArticle:
    article_id = next(_ids)
    return StoredArticle(
        id=article_id,
        article=Article(
            url=f"https://x.example/{article_id}",
            url_key=f"x.example/{article_id}",
            source_id=source_id,
            region="vn",
            topic="general",
            lang=lang,
            title=f"{story} ({source_id})",
            blurb="",
            image_url=None,
            published_at=NOW - timedelta(hours=hours_ago),
        ),
        tag=Tag("finance", country, text_importance, "s", story, "m"),
        score=Score(importance, 0.8, "finance", 0.9, breaking) if importance is not None else None,
    )


def story_of(*articles: StoredArticle):
    [story] = build_stories(list(articles), SOURCES)
    return story


def test_feeds_of_one_newsroom_count_as_one_outlet() -> None:
    story = story_of(
        stored("s", "vnexpress-moinhat"),
        stored("s", "vnexpress-noibat"),
        stored("s", "vnexpress-kinhdoanh"),
    )
    assert story.outlets == {"vnexpress"}
    assert story.editor_pick


def test_lead_is_most_important_then_editor_pick() -> None:
    top = stored("s", "tuoitre", importance=3.5)
    story = story_of(stored("s", "dantri", importance=3.0), top)
    assert story.lead is top
    assert story.importance == 3.5

    pick = stored("s", "vnexpress-noibat", importance=3.0)
    assert story_of(stored("s", "dantri", importance=3.0), pick).lead is pick


def test_text_importance_is_the_fallback_without_jev() -> None:
    story = story_of(stored("s", "tuoitre", importance=None, text_importance=4))
    assert story.importance == 4.0
    assert story.confidence is None


@pytest.mark.parametrize(
    ("articles", "reason"),
    [
        # Rule 1: coverage by 3 outlets.
        ([("tuoitre", 3.0), ("dantri", 2.0), ("cafef", 2.0)], "3 outlets"),
        # The daily market report: 3 outlets but routine (2.9 on 2026-09-22), so no.
        ([("tuoitre", 2.9), ("dantri", 2.9), ("cafef", 2.9)], None),
        # Three VnExpress feeds are still one outlet.
        ([("vnexpress-moinhat", 3.0), ("vnexpress-kinhdoanh", 3.0), ("tuoitre", 3.0)], None),
        # Rule 2: historic importance alone.
        ([("tuoitre", 4.6)], "importance 4.6"),
        # Rule 3: major importance with a second outlet.
        ([("tuoitre", 3.6), ("dantri", 2.0)], "importance 3.6 + 2 outlets"),
        # Rule 3: major importance picked by editors.
        ([("vnexpress-noibat", 3.6)], "importance 3.6 + editor pick"),
        # Major importance alone is not enough.
        ([("tuoitre", 4.4)], None),
    ],
)
def test_rules(articles: list[tuple[str, float]], reason: str | None) -> None:
    story = story_of(*(stored("s", source_id, importance) for source_id, importance in articles))
    assert breaking_reason(story, RULES) == reason


def test_breaking_probability_gates_importance_rules() -> None:
    # A Nikkei opinion piece scored 4.8 but only 0.26 breaking on 2026-09-22.
    opinion = story_of(stored("s", "tuoitre", 4.8, breaking=0.26))
    assert breaking_reason(opinion, RULES) is None
    # Coverage does not need Jev at all.
    covered = story_of(*(stored("t", s, 3.2, breaking=0.1) for s in ("tuoitre", "dantri", "cafef")))
    assert breaking_reason(covered, RULES) == "3 outlets"


def test_importance_rules_need_jev() -> None:
    text_only = story_of(stored("s", "tuoitre", importance=None, text_importance=5))
    assert breaking_reason(text_only, RULES) is None


def test_only_fresh_coverage_counts() -> None:
    articles = [
        stored("s", "tuoitre", 3.0),
        stored("s", "dantri", 3.0),
        stored("s", "cafef", 3.0, hours_ago=RULES.window_hours + 1),
    ]
    assert find_breaking(articles, SOURCES, RULES, NOW, set()) == []


def test_announced_stories_are_skipped_and_output_is_capped() -> None:
    articles = [stored(f"s{i}", "tuoitre", 4.5 + i / 100) for i in range(8)]
    found = find_breaking(articles, SOURCES, RULES, NOW, {"s7"})
    keys = [candidate.story.key for candidate in found]
    assert "s7" not in keys
    assert len(keys) == RULES.max_per_run
    assert keys[0] == "s6"  # strongest first


def test_articles_from_disabled_sources_are_ignored() -> None:
    kept = stored("s", "tuoitre")
    assert [story.articles for story in build_stories([kept, stored("s", "tinhte")], SOURCES)] == [
        [kept]
    ]


def test_vietnam_stories_lead_with_a_vietnamese_headline() -> None:
    # The FTSE upgrade on 2026-09-23: Nikkei scored highest, but it is Vietnam's news.
    nikkei = stored("ftse", "dantri", importance=3.6, lang="en")
    cafef = stored("ftse", "cafef", importance=3.2, lang="vi")
    assert story_of(nikkei, cafef).lead is cafef

    # A much stronger foreign report still leads.
    stronger = stored("ftse", "dantri", importance=4.4, lang="en")
    assert story_of(stronger, stored("ftse", "cafef", importance=3.2)).lead is stronger


def test_foreign_stories_still_lead_with_the_most_important_article() -> None:
    english = stored("summit", "dantri", importance=3.6, lang="en", country="US")
    vietnamese = stored("summit", "cafef", importance=3.2, lang="vi", country="US")
    assert story_of(english, vietnamese).lead is english
