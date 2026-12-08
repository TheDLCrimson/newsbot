import sqlite3
from datetime import timedelta
from pathlib import Path

from conftest import NOW

from newsbot.models import Article, Score, Tag
from newsbot.store import (
    _MIGRATIONS,
    ARTICLE_RETENTION,
    SEEN_RETENTION,
    BreakingDecision,
    Store,
)


def make_article(key: str, published_hours_ago: float = 1) -> Article:
    return Article(
        url=f"https://example.com/{key}",
        url_key=f"example.com/{key}",
        source_id="src",
        region="vn",
        topic="general",
        lang="vi",
        title=f"Title {key}",
        blurb="",
        image_url=None,
        published_at=NOW - timedelta(hours=published_hours_ago),
    )


def test_add_new_skips_duplicates(store: Store) -> None:
    assert len(store.add_new([make_article("a"), make_article("b")], NOW)) == 2
    added = store.add_new([make_article("b"), make_article("c")], NOW)
    assert [a.url_key for a in added] == ["example.com/c"]
    assert store.count_articles() == 3


def test_add_new_dedupes_within_one_batch(store: Store) -> None:
    assert len(store.add_new([make_article("a"), make_article("a")], NOW)) == 1


def test_pruned_article_is_still_remembered(store: Store) -> None:
    store.add_new([make_article("a")], NOW)
    later = NOW + ARTICLE_RETENTION + timedelta(hours=1)
    assert store.prune(later) == (1, 0)
    assert store.count_articles() == 0
    # The URL is still in seen_urls, so the item cannot be ingested again.
    assert store.add_new([make_article("a")], later) == []


def test_seen_urls_expire_eventually(store: Store) -> None:
    store.add_new([make_article("a")], NOW)
    much_later = NOW + SEEN_RETENTION + timedelta(hours=1)
    assert store.prune(much_later) == (1, 1)
    assert len(store.add_new([make_article("a")], much_later)) == 1


def test_feed_state_tracks_failures_and_recovery(store: Store) -> None:
    store.record_fetch_failure("src", "timeout", NOW)
    store.record_fetch_failure("src", "timeout again", NOW)
    state = store.feed_state("src")
    assert state is not None
    assert (state.consecutive_failures, state.last_error) == (2, "timeout again")

    store.record_fetch_success("src", '"etag-1"', "Tue, 22 Sep 2026 15:00:00 GMT", NOW)
    state = store.feed_state("src")
    assert state is not None
    assert state.consecutive_failures == 0
    assert state.etag == '"etag-1"'
    assert state.last_success_at == NOW


def test_migrations_run_once(tmp_path: Path) -> None:
    path = tmp_path / "news.db"
    with Store(path) as first:
        first.add_new([make_article("a")], NOW)
        version = first.schema_version
    with Store(path) as reopened:
        assert reopened.schema_version == version
        assert reopened.count_articles() == 1


def _ids(store: Store) -> list[int]:
    return [s.id for s in store.recent_articles(NOW - timedelta(days=3))]


def test_upgrades_a_v1_database_in_place(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(_MIGRATIONS[0] + "\nPRAGMA user_version = 1;")
    old.execute(
        "INSERT INTO articles (url_key, url, source_id, region, topic, lang, title, blurb,"
        " published_at, fetched_at) VALUES ('k', 'https://k', 's', 'vn', 'general', 'vi',"
        " 'Old article', '', '2026-09-22T10:00:00Z', '2026-09-22T10:00:00Z')"
    )
    old.commit()
    old.close()

    with Store(path) as upgraded:
        assert upgraded.schema_version == len(_MIGRATIONS)
        [article] = upgraded.untagged(NOW - timedelta(days=1), max_attempts=3, limit=100)
        assert article.article.title == "Old article"
        assert (article.tag, article.score) == (None, None)


def test_tags_and_scores_round_trip(store: Store) -> None:
    store.add_new([make_article("a"), make_article("b")], NOW)
    first, second = _ids(store)[::-1]
    tag = Tag("finance", "VN", 3, "Gold hit a record.", "sjc-gold-record", "deepseek/x")
    score = Score(3.4, 0.7, "finance", 0.95, 0.2)
    store.save_tags({first: tag}, NOW)
    store.save_score(first, score, NOW)

    [loaded] = store.tagged_articles(NOW - timedelta(days=1))
    assert (loaded.id, loaded.tag, loaded.score) == (first, tag, score)
    assert loaded.importance == 3.4
    assert [s.id for s in store.untagged(NOW - timedelta(days=1), 3, 100)] == [second]
    assert [s.id for s in store.unscored(NOW - timedelta(days=1), 3, 100)] == [second]


def test_failed_attempts_eventually_give_up(store: Store) -> None:
    store.add_new([make_article("a")], NOW)
    [article_id] = _ids(store)
    for _ in range(3):
        assert store.untagged(NOW - timedelta(days=1), max_attempts=3, limit=100)
        store.record_failed_attempts("tag", [article_id])
    assert store.untagged(NOW - timedelta(days=1), max_attempts=3, limit=100) == []
    assert store.unscored(NOW - timedelta(days=1), max_attempts=3, limit=100)  # independent counter


def test_known_stories_use_best_summary_and_recency(store: Store) -> None:
    store.add_new(
        [make_article("old", 10), make_article("new-low", 1), make_article("new-high", 2)], NOW
    )
    ids = {
        s.article.url_key.split("/")[-1]: s.id
        for s in store.recent_articles(NOW - timedelta(days=1))
    }
    store.save_tags(
        {
            ids["old"]: Tag("world", "XX", 2, "Old story.", "old-story", "m"),
            ids["new-low"]: Tag("world", "XX", 1, "Minor angle.", "hot-story", "m"),
            ids["new-high"]: Tag("world", "XX", 4, "Main angle.", "hot-story", "m"),
        },
        NOW,
    )
    known = store.known_stories(NOW - timedelta(days=1), limit=10)
    assert list(known.items()) == [("hot-story", "Main angle."), ("old-story", "Old story.")]
    assert list(store.known_stories(NOW - timedelta(days=1), limit=1)) == ["hot-story"]


def test_breaking_decisions_are_scoped_by_mode_and_pruned(store: Store) -> None:
    decision = BreakingDecision("hot-story", "dry-run", NOW, "3 outlets", 3, 2.8, 1)
    store.record_breaking(decision)
    assert store.breaking_decided("dry-run", NOW - timedelta(hours=1)) == {"hot-story"}
    assert store.breaking_decided("live", NOW - timedelta(hours=1)) == set()
    assert store.breaking_decisions("dry-run", NOW - timedelta(hours=1)) == [decision]

    store.prune(NOW + ARTICLE_RETENTION + timedelta(hours=1))
    assert store.breaking_decisions("dry-run", NOW - timedelta(days=30)) == []


def test_a_backlog_is_worked_from_the_fresh_end(store: Store) -> None:
    # After an outage #breaking judges a six hour window, so tagging the oldest articles
    # first would leave that window unjudged while stale news is processed instead.
    store.add_new(
        [
            Article(
                url=f"https://x.example/{hours}",
                url_key=f"x.example/{hours}",
                source_id="s",
                region="vn",
                topic="general",
                lang="vi",
                title=f"{hours}h old",
                blurb="",
                image_url=None,
                published_at=NOW - timedelta(hours=hours),
            )
            for hours in (1, 5, 10, 20)
        ],
        NOW,
    )

    picked = store.untagged(NOW - timedelta(days=2), 3, limit=2)
    assert [a.article.title for a in picked] == ["5h old", "1h old"]  # freshest two...
    # ...but handed back oldest first, so the earlier article names the story.
    assert picked[0].article.published_at < picked[1].article.published_at

    scored = store.unscored(NOW - timedelta(days=2), 3, limit=2)
    assert [a.article.title for a in scored] == ["1h old", "5h old"]
