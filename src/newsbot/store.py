"""SQLite storage.

Retention rules, and why they cannot cause duplicate posts:
- Ingest skips articles published more than MAX_ARTICLE_AGE ago (see pipeline.py).
- `articles` rows are deleted ARTICLE_RETENTION after they were fetched.
- `seen_urls` remembers every URL for SEEN_RETENTION, which is longer than both,
  so an item that lingers in a feed (or has no date) is never ingested twice.
"""

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from newsbot.models import NEUTRAL_INTEREST, Article, Score, StoredArticle, Tag
from newsbot.timeutil import from_db, to_db

ARTICLE_RETENTION = timedelta(days=7)
SEEN_RETENTION = timedelta(days=30)
# `reactions` is never pruned: a few rows a day, and it is the only record of what the
# reader actually engaged with once the articles themselves are gone.

# Append-only. Each entry upgrades the schema by one version (tracked in PRAGMA user_version).
_MIGRATIONS = [
    """
    CREATE TABLE articles (
        id           INTEGER PRIMARY KEY,
        url_key      TEXT NOT NULL UNIQUE,
        url          TEXT NOT NULL,
        source_id    TEXT NOT NULL,
        region       TEXT NOT NULL,
        topic        TEXT NOT NULL,
        lang         TEXT NOT NULL,
        title        TEXT NOT NULL,
        blurb        TEXT NOT NULL,
        image_url    TEXT,
        published_at TEXT NOT NULL,
        fetched_at   TEXT NOT NULL
    );
    CREATE INDEX articles_published_at ON articles (published_at);
    CREATE INDEX articles_fetched_at ON articles (fetched_at);

    CREATE TABLE seen_urls (
        url_key       TEXT PRIMARY KEY,
        first_seen_at TEXT NOT NULL
    ) WITHOUT ROWID;
    CREATE INDEX seen_urls_first_seen_at ON seen_urls (first_seen_at);

    CREATE TABLE feed_state (
        source_id            TEXT PRIMARY KEY,
        etag                 TEXT,
        last_modified        TEXT,
        last_success_at      TEXT,
        last_error           TEXT,
        last_error_at        TEXT,
        consecutive_failures INTEGER NOT NULL DEFAULT 0
    ) WITHOUT ROWID;
    """,
    """
    ALTER TABLE articles ADD COLUMN tag_category   TEXT;
    ALTER TABLE articles ADD COLUMN tag_country    TEXT;
    ALTER TABLE articles ADD COLUMN tag_importance INTEGER;
    ALTER TABLE articles ADD COLUMN tag_summary    TEXT;
    ALTER TABLE articles ADD COLUMN story_key      TEXT;
    ALTER TABLE articles ADD COLUMN tag_model      TEXT;
    ALTER TABLE articles ADD COLUMN tagged_at      TEXT;
    ALTER TABLE articles ADD COLUMN tag_attempts   INTEGER NOT NULL DEFAULT 0;

    ALTER TABLE articles ADD COLUMN score_importance            REAL;
    ALTER TABLE articles ADD COLUMN score_importance_confidence REAL;
    ALTER TABLE articles ADD COLUMN score_category              TEXT;
    ALTER TABLE articles ADD COLUMN score_category_confidence   REAL;
    ALTER TABLE articles ADD COLUMN score_breaking              REAL;
    ALTER TABLE articles ADD COLUMN scored_at                   TEXT;
    ALTER TABLE articles ADD COLUMN score_attempts              INTEGER NOT NULL DEFAULT 0;

    CREATE INDEX articles_story_key ON articles (story_key);

    -- One row per story sent (or, in dry-run mode, that would have been sent) to #breaking.
    CREATE TABLE breaking (
        story_key       TEXT NOT NULL,
        mode            TEXT NOT NULL,  -- 'dry-run' or 'live'
        decided_at      TEXT NOT NULL,
        reason          TEXT NOT NULL,
        outlets         INTEGER NOT NULL,
        importance      REAL NOT NULL,
        lead_article_id INTEGER NOT NULL,
        message_id      TEXT,
        PRIMARY KEY (story_key, mode)
    ) WITHOUT ROWID;
    CREATE INDEX breaking_decided_at ON breaking (decided_at);
    """,
    """
    -- One daily briefing forum post per Vietnam-time day.
    CREATE TABLE briefings (
        day                TEXT PRIMARY KEY,  -- YYYY-MM-DD in GMT+7
        created_at         TEXT NOT NULL,
        intro              TEXT NOT NULL,
        thread_id          TEXT,
        starter_message_id TEXT,
        finished_at        TEXT
    ) WITHOUT ROWID;

    -- The briefing's plan, saved before posting so a crashed run resumes exactly.
    CREATE TABLE briefing_items (
        day             TEXT NOT NULL,
        position        INTEGER NOT NULL,
        section         TEXT NOT NULL,
        story_key       TEXT NOT NULL,
        lead_article_id INTEGER NOT NULL,
        message_id      TEXT,
        channel_id      TEXT,
        PRIMARY KEY (day, position)
    ) WITHOUT ROWID;
    """,
    """
    -- Story pairs the decision model judged to be different events, so they are not
    -- re-checked every hour. key_a sorts before key_b.
    CREATE TABLE merge_rejections (
        key_a      TEXT NOT NULL,
        key_b      TEXT NOT NULL,
        checked_at TEXT NOT NULL,
        PRIMARY KEY (key_a, key_b)
    ) WITHOUT ROWID;
    """,
    """
    -- Each section of a day's briefing is its own forum post, so readers can follow just
    -- the categories they care about. The per-day row only tracks whether the day is done.
    CREATE TABLE briefing_posts (
        day                TEXT NOT NULL,
        section            TEXT NOT NULL,
        thread_id          TEXT,
        starter_message_id TEXT,
        summary_at         TEXT,
        PRIMARY KEY (day, section)
    ) WITHOUT ROWID;

    CREATE TABLE briefings_new (
        day         TEXT PRIMARY KEY,
        created_at  TEXT NOT NULL,
        finished_at TEXT
    ) WITHOUT ROWID;
    INSERT INTO briefings_new (day, created_at, finished_at)
        SELECT day, created_at, finished_at FROM briefings;
    DROP TABLE briefings;
    ALTER TABLE briefings_new RENAME TO briefings;
    """,
    """
    -- How likely this reader is to open the article, as opposed to how important it is.
    -- NULL on rows tagged before this column existed, read as the neutral 3.
    ALTER TABLE articles ADD COLUMN tag_interest INTEGER;

    -- Reactions the reader left on a briefing story. Category, country and headline are
    -- copied in rather than joined, because the article row is pruned after a week and
    -- this table is the long-term record of what the reader likes.
    CREATE TABLE reactions (
        day        TEXT NOT NULL,
        position   INTEGER NOT NULL,
        story_key  TEXT NOT NULL,
        category   TEXT NOT NULL,
        country    TEXT NOT NULL,
        title      TEXT NOT NULL,
        positive   INTEGER NOT NULL,
        negative   INTEGER NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (day, position)
    ) WITHOUT ROWID;
    CREATE INDEX reactions_day ON reactions (day);
    """,
    """
    -- One standing forum post per section, reused every day and retitled with the latest
    -- date. Readers follow each category once instead of chasing a new post daily.
    CREATE TABLE section_posts (
        section    TEXT PRIMARY KEY,
        thread_id  TEXT NOT NULL,
        created_at TEXT NOT NULL
    ) WITHOUT ROWID;
    """,
]


@dataclass(frozen=True, slots=True)
class BreakingDecision:
    story_key: str
    mode: str
    decided_at: datetime
    reason: str
    outlets: int
    importance: float
    lead_article_id: int
    message_id: str | None = None


@dataclass(frozen=True, slots=True)
class BriefingItem:
    position: int
    section: str
    story_key: str
    lead_article_id: int
    message_id: str | None = None
    channel_id: str | None = None


@dataclass(frozen=True, slots=True)
class BriefingPost:
    """One forum post: a section of a day's briefing."""

    section: str
    thread_id: str | None = None
    starter_message_id: str | None = None
    summary_posted: bool = False


@dataclass(frozen=True, slots=True)
class Briefing:
    day: str
    finished: bool
    items: list[BriefingItem]
    posts: dict[str, BriefingPost]


@dataclass(frozen=True, slots=True)
class Reaction:
    """What the reader did with one briefing story. Counts exclude the bot's own seeds."""

    day: str
    position: int
    story_key: str
    category: str
    country: str
    title: str
    positive: int
    negative: int

    @property
    def signal(self) -> int:
        """+1 if the reader liked it, -1 if they waved it off, 0 if they did neither."""
        if self.positive > self.negative:
            return 1
        return -1 if self.negative > self.positive else 0


@dataclass(frozen=True, slots=True)
class FeedState:
    source_id: str
    etag: str | None
    last_modified: str | None
    last_success_at: datetime | None
    last_error: str | None
    consecutive_failures: int


class Store:
    def __init__(self, path: Path | str) -> None:
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path)
        self._db.row_factory = sqlite3.Row
        self._migrate()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._db.close()

    @property
    def schema_version(self) -> int:
        return self._db.execute("PRAGMA user_version").fetchone()[0]

    def _migrate(self) -> None:
        # executescript() commits before running, so the transaction is spelled out in the
        # script itself: a failing migration leaves the schema exactly as it was.
        for version in range(self.schema_version, len(_MIGRATIONS)):
            try:
                self._db.executescript(
                    f"BEGIN;\n{_MIGRATIONS[version]}\nPRAGMA user_version = {version + 1};\nCOMMIT;"
                )
            except sqlite3.Error:
                self._db.rollback()
                raise

    def add_new(self, articles: Iterable[Article], fetched_at: datetime) -> list[Article]:
        """Insert articles never seen before and return them."""
        added: list[Article] = []
        with self._db:
            for article in articles:
                seen = self._db.execute(
                    "INSERT OR IGNORE INTO seen_urls (url_key, first_seen_at) VALUES (?, ?)",
                    (article.url_key, to_db(fetched_at)),
                )
                if seen.rowcount == 0:
                    continue
                self._db.execute(
                    """
                    INSERT INTO articles (url_key, url, source_id, region, topic, lang,
                                          title, blurb, image_url, published_at, fetched_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        article.url_key,
                        article.url,
                        article.source_id,
                        article.region,
                        article.topic,
                        article.lang,
                        article.title,
                        article.blurb,
                        article.image_url,
                        to_db(article.published_at),
                        to_db(fetched_at),
                    ),
                )
                added.append(article)
        return added

    def feed_state(self, source_id: str) -> FeedState | None:
        row = self._db.execute(
            "SELECT * FROM feed_state WHERE source_id = ?", (source_id,)
        ).fetchone()
        return _feed_state(row) if row else None

    def feed_states(self) -> list[FeedState]:
        rows = self._db.execute("SELECT * FROM feed_state ORDER BY source_id").fetchall()
        return [_feed_state(row) for row in rows]

    def record_fetch_success(
        self, source_id: str, etag: str | None, last_modified: str | None, at: datetime
    ) -> None:
        with self._db:
            self._db.execute(
                """
                INSERT INTO feed_state (source_id, etag, last_modified, last_success_at,
                                        consecutive_failures)
                VALUES (?, ?, ?, ?, 0)
                ON CONFLICT (source_id) DO UPDATE SET
                    etag = excluded.etag,
                    last_modified = excluded.last_modified,
                    last_success_at = excluded.last_success_at,
                    consecutive_failures = 0
                """,
                (source_id, etag, last_modified, to_db(at)),
            )

    def record_fetch_failure(self, source_id: str, error: str, at: datetime) -> None:
        with self._db:
            self._db.execute(
                """
                INSERT INTO feed_state (source_id, last_error, last_error_at,
                                        consecutive_failures)
                VALUES (?, ?, ?, 1)
                ON CONFLICT (source_id) DO UPDATE SET
                    last_error = excluded.last_error,
                    last_error_at = excluded.last_error_at,
                    consecutive_failures = consecutive_failures + 1
                """,
                (source_id, error, to_db(at)),
            )

    def prune(self, now: datetime) -> tuple[int, int]:
        """Delete expired rows. Returns (articles deleted, seen URLs deleted)."""
        cutoff = to_db(now - ARTICLE_RETENTION)
        with self._db:
            articles = self._db.execute(
                "DELETE FROM articles WHERE fetched_at < ?", (cutoff,)
            ).rowcount
            seen = self._db.execute(
                "DELETE FROM seen_urls WHERE first_seen_at < ?", (to_db(now - SEEN_RETENTION),)
            ).rowcount
            self._db.execute("DELETE FROM breaking WHERE decided_at < ?", (cutoff,))
            old_days = "SELECT day FROM briefings WHERE created_at < ?"
            self._db.execute(f"DELETE FROM briefing_items WHERE day IN ({old_days})", (cutoff,))
            self._db.execute(f"DELETE FROM briefing_posts WHERE day IN ({old_days})", (cutoff,))
            self._db.execute("DELETE FROM briefings WHERE created_at < ?", (cutoff,))
            self._db.execute("DELETE FROM merge_rejections WHERE checked_at < ?", (cutoff,))
        return articles, seen

    def untagged(self, since: datetime, max_attempts: int, limit: int) -> list[StoredArticle]:
        """Articles still waiting for the text model: the freshest `limit`, oldest first.

        The two orderings do different jobs. Picking the freshest matters when there is a
        backlog, after a cold start or an outage: #breaking judges a six hour window, and
        working from the old end leaves that window unjudged for hours while stale news
        gets tagged instead. Whatever is left over ages out of the enrichment window on
        its own, which is the right fate for news nobody is waiting for.

        Handing them back oldest first matters within the batch, so an event is named by
        its earliest article and later ones reuse that key.
        """
        rows = self._db.execute(
            """
            SELECT * FROM (
                SELECT * FROM articles
                WHERE tagged_at IS NULL AND tag_attempts < ? AND published_at >= ?
                ORDER BY published_at DESC, id DESC
                LIMIT ?
            ) ORDER BY published_at, id
            """,
            (max_attempts, to_db(since), limit),
        ).fetchall()
        return [_stored_article(row) for row in rows]

    def unscored(self, since: datetime, max_attempts: int, limit: int) -> list[StoredArticle]:
        """Articles still waiting for the decision model, freshest first. These are scored
        in parallel, so unlike tagging the order within the batch carries no meaning."""
        rows = self._db.execute(
            """
            SELECT * FROM articles
            WHERE scored_at IS NULL AND score_attempts < ? AND published_at >= ?
            ORDER BY published_at DESC, id DESC
            LIMIT ?
            """,
            (max_attempts, to_db(since), limit),
        ).fetchall()
        return [_stored_article(row) for row in rows]

    def save_tags(self, tags: dict[int, Tag], at: datetime) -> None:
        with self._db:
            self._db.executemany(
                """
                UPDATE articles SET tag_category = ?, tag_country = ?, tag_importance = ?,
                    tag_summary = ?, story_key = ?, tag_model = ?, tag_interest = ?,
                    tagged_at = ?, tag_attempts = tag_attempts + 1
                WHERE id = ?
                """,
                [
                    (
                        t.category,
                        t.country,
                        t.importance,
                        t.summary,
                        t.story_key,
                        t.model,
                        t.interest,
                        to_db(at),
                        article_id,
                    )
                    for article_id, t in tags.items()
                ],
            )

    def save_score(self, article_id: int, score: Score, at: datetime) -> None:
        with self._db:
            self._db.execute(
                """
                UPDATE articles SET score_importance = ?, score_importance_confidence = ?,
                    score_category = ?, score_category_confidence = ?, score_breaking = ?,
                    scored_at = ?, score_attempts = score_attempts + 1
                WHERE id = ?
                """,
                (
                    score.importance,
                    score.importance_confidence,
                    score.category,
                    score.category_confidence,
                    score.breaking,
                    to_db(at),
                    article_id,
                ),
            )

    def record_failed_attempts(self, kind: str, article_ids: Iterable[int]) -> None:
        """Count a failed tag or score attempt; articles give up after max_attempts."""
        column = {"tag": "tag_attempts", "score": "score_attempts"}[kind]
        with self._db:
            self._db.executemany(
                f"UPDATE articles SET {column} = {column} + 1 WHERE id = ?",
                [(article_id,) for article_id in article_ids],
            )

    def known_stories(self, since: datetime, limit: int) -> dict[str, str]:
        """Recent story keys with one summary each, most recently active first."""
        rows = self._db.execute(
            """
            SELECT story_key, tag_summary FROM (
                SELECT story_key, tag_summary, published_at,
                       ROW_NUMBER() OVER (
                           PARTITION BY story_key ORDER BY tag_importance DESC, id
                       ) AS rank,
                       MAX(published_at) OVER (PARTITION BY story_key) AS last_seen
                FROM articles
                WHERE story_key IS NOT NULL AND published_at >= ?
            )
            WHERE rank = 1
            ORDER BY last_seen DESC
            LIMIT ?
            """,
            (to_db(since), limit),
        ).fetchall()
        return {row["story_key"]: row["tag_summary"] for row in rows}

    def tagged_articles(self, since: datetime) -> list[StoredArticle]:
        rows = self._db.execute(
            """
            SELECT * FROM articles WHERE tagged_at IS NOT NULL AND published_at >= ?
            ORDER BY published_at, id
            """,
            (to_db(since),),
        ).fetchall()
        return [_stored_article(row) for row in rows]

    def breaking_decided(self, mode: str, since: datetime) -> set[str]:
        rows = self._db.execute(
            "SELECT story_key FROM breaking WHERE mode = ? AND decided_at >= ?",
            (mode, to_db(since)),
        ).fetchall()
        return {row["story_key"] for row in rows}

    def record_breaking(self, decision: BreakingDecision) -> None:
        with self._db:
            self._db.execute(
                """
                INSERT OR REPLACE INTO breaking (story_key, mode, decided_at, reason, outlets,
                                                 importance, lead_article_id, message_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    decision.story_key,
                    decision.mode,
                    to_db(decision.decided_at),
                    decision.reason,
                    decision.outlets,
                    decision.importance,
                    decision.lead_article_id,
                    decision.message_id,
                ),
            )

    def breaking_decisions(self, mode: str, since: datetime) -> list[BreakingDecision]:
        rows = self._db.execute(
            "SELECT * FROM breaking WHERE mode = ? AND decided_at >= ? ORDER BY decided_at",
            (mode, to_db(since)),
        ).fetchall()
        return [
            BreakingDecision(
                story_key=row["story_key"],
                mode=row["mode"],
                decided_at=from_db(row["decided_at"]),
                reason=row["reason"],
                outlets=row["outlets"],
                importance=row["importance"],
                lead_article_id=row["lead_article_id"],
                message_id=row["message_id"],
            )
            for row in rows
        ]

    def briefed_story_keys(self, since_day: str) -> set[str]:
        """Stories already placed in a briefing on `since_day` or later."""
        rows = self._db.execute(
            "SELECT DISTINCT story_key FROM briefing_items WHERE day >= ?", (since_day,)
        ).fetchall()
        return {row["story_key"] for row in rows}

    def story_keys_tagged_since(self, since: datetime) -> set[str]:
        rows = self._db.execute(
            "SELECT DISTINCT story_key FROM articles WHERE tagged_at >= ?", (to_db(since),)
        ).fetchall()
        return {row["story_key"] for row in rows}

    def merge_rejected(self, key_a: str, key_b: str) -> bool:
        pair = tuple(sorted((key_a, key_b)))
        row = self._db.execute(
            "SELECT 1 FROM merge_rejections WHERE key_a = ? AND key_b = ?", pair
        ).fetchone()
        return row is not None

    def record_merge_rejection(self, key_a: str, key_b: str, at: datetime) -> None:
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO merge_rejections (key_a, key_b, checked_at)"
                " VALUES (?, ?, ?)",
                (*sorted((key_a, key_b)), to_db(at)),
            )

    def announced_story_keys(self) -> set[str]:
        rows = self._db.execute("SELECT DISTINCT story_key FROM breaking").fetchall()
        return {row["story_key"] for row in rows}

    def merge_story_keys(self, canonical: str, others: list[str]) -> None:
        """Fold `others` into `canonical`, keeping one #breaking record per story and mode."""
        marks = ", ".join("?" * len(others))
        with self._db:
            self._db.execute(
                f"UPDATE articles SET story_key = ? WHERE story_key IN ({marks})",
                (canonical, *others),
            )
            self._db.execute(
                f"""
                UPDATE OR IGNORE breaking SET story_key = ? WHERE story_key IN ({marks})
                """,
                (canonical, *others),
            )
            # Rows left behind collided with an existing record for the canonical key.
            self._db.execute(f"DELETE FROM breaking WHERE story_key IN ({marks})", others)

    def update_breaking_outlets(self, story_key: str, mode: str, outlets: int) -> None:
        with self._db:
            self._db.execute(
                "UPDATE breaking SET outlets = ? WHERE story_key = ? AND mode = ?",
                (outlets, story_key, mode),
            )

    def story_articles(self, story_key: str, since: datetime) -> list[StoredArticle]:
        rows = self._db.execute(
            """
            SELECT * FROM articles WHERE story_key = ? AND published_at >= ?
            ORDER BY published_at, id
            """,
            (story_key, to_db(since)),
        ).fetchall()
        return [_stored_article(row) for row in rows]

    def create_briefing(self, day: str, items: list[BriefingItem], at: datetime) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO briefings (day, created_at) VALUES (?, ?)", (day, to_db(at))
            )
            self._db.executemany(
                "INSERT INTO briefing_posts (day, section) VALUES (?, ?)",
                [(day, section) for section in dict.fromkeys(item.section for item in items)],
            )
            self._db.executemany(
                """
                INSERT INTO briefing_items (day, position, section, story_key, lead_article_id)
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (day, item.position, item.section, item.story_key, item.lead_article_id)
                    for item in items
                ],
            )

    def briefing(self, day: str) -> Briefing | None:
        row = self._db.execute("SELECT * FROM briefings WHERE day = ?", (day,)).fetchone()
        if row is None:
            return None
        items = self._db.execute(
            "SELECT * FROM briefing_items WHERE day = ? ORDER BY position", (day,)
        ).fetchall()
        posts = self._db.execute("SELECT * FROM briefing_posts WHERE day = ?", (day,)).fetchall()
        return Briefing(
            day=day,
            finished=row["finished_at"] is not None,
            posts={
                post["section"]: BriefingPost(
                    section=post["section"],
                    thread_id=post["thread_id"],
                    starter_message_id=post["starter_message_id"],
                    summary_posted=post["summary_at"] is not None,
                )
                for post in posts
            },
            items=[
                BriefingItem(
                    position=item["position"],
                    section=item["section"],
                    story_key=item["story_key"],
                    lead_article_id=item["lead_article_id"],
                    message_id=item["message_id"],
                    channel_id=item["channel_id"],
                )
                for item in items
            ],
        )

    def set_briefing_thread(
        self, day: str, section: str, thread_id: str, starter_message_id: str
    ) -> None:
        with self._db:
            self._db.execute(
                """
                UPDATE briefing_posts SET thread_id = ?, starter_message_id = ?
                WHERE day = ? AND section = ?
                """,
                (thread_id, starter_message_id, day, section),
            )

    def finish_briefing_post(self, day: str, section: str, at: datetime) -> None:
        """The section's summary is out, so a rerun must not post it again."""
        with self._db:
            self._db.execute(
                "UPDATE briefing_posts SET summary_at = ? WHERE day = ? AND section = ?",
                (to_db(at), day, section),
            )

    def set_briefing_item_message(
        self, day: str, position: int, message_id: str, channel_id: str
    ) -> None:
        with self._db:
            self._db.execute(
                """
                UPDATE briefing_items SET message_id = ?, channel_id = ?
                WHERE day = ? AND position = ?
                """,
                (message_id, channel_id, day, position),
            )

    def section_thread(self, section: str) -> str | None:
        """The standing forum post for a section, if one has been opened."""
        row = self._db.execute(
            "SELECT thread_id FROM section_posts WHERE section = ?", (section,)
        ).fetchone()
        return row["thread_id"] if row else None

    def set_section_thread(self, section: str, thread_id: str, at: datetime) -> None:
        with self._db:
            self._db.execute(
                """
                INSERT INTO section_posts (section, thread_id, created_at) VALUES (?, ?, ?)
                ON CONFLICT (section) DO UPDATE SET thread_id = excluded.thread_id
                """,
                (section, thread_id, to_db(at)),
            )

    def posted_days(self, since_day: str) -> list[tuple[str, Briefing]]:
        """Briefings from `since_day` onwards that have posts on Discord, newest first."""
        rows = self._db.execute(
            "SELECT day FROM briefings WHERE day >= ? ORDER BY day DESC", (since_day,)
        ).fetchall()
        days = [(row["day"], self.briefing(row["day"])) for row in rows]
        return [(day, briefing) for day, briefing in days if briefing is not None]

    def record_reactions(self, rows: Iterable["Reaction"], at: datetime) -> int:
        """Store the latest counts for each story. Replaces, since Discord reports totals."""
        values = [
            (
                r.day,
                r.position,
                r.story_key,
                r.category,
                r.country,
                r.title,
                r.positive,
                r.negative,
                to_db(at),
            )
            for r in rows
        ]
        with self._db:
            self._db.executemany(
                """
                INSERT INTO reactions
                    (day, position, story_key, category, country, title, positive,
                     negative, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (day, position) DO UPDATE SET
                    positive = excluded.positive,
                    negative = excluded.negative,
                    updated_at = excluded.updated_at
                """,
                values,
            )
        return len(values)

    def reactions(self, since_day: str) -> list["Reaction"]:
        """Reacted-to stories from `since_day` onwards, newest first."""
        rows = self._db.execute(
            "SELECT * FROM reactions WHERE day >= ? ORDER BY day DESC, position", (since_day,)
        ).fetchall()
        return [
            Reaction(
                day=row["day"],
                position=row["position"],
                story_key=row["story_key"],
                category=row["category"],
                country=row["country"],
                title=row["title"],
                positive=row["positive"],
                negative=row["negative"],
            )
            for row in rows
        ]

    def finish_briefing(self, day: str, at: datetime) -> None:
        with self._db:
            self._db.execute("UPDATE briefings SET finished_at = ? WHERE day = ?", (to_db(at), day))

    def article(self, article_id: int) -> StoredArticle | None:
        row = self._db.execute("SELECT * FROM articles WHERE id = ?", (article_id,)).fetchone()
        return _stored_article(row) if row else None

    def count_by_source(self, since: datetime) -> dict[str, int]:
        rows = self._db.execute(
            """
            SELECT source_id, COUNT(*) AS n FROM articles
            WHERE fetched_at >= ? GROUP BY source_id
            """,
            (to_db(since),),
        ).fetchall()
        return {row["source_id"]: row["n"] for row in rows}

    def count_articles(self) -> int:
        return self._db.execute("SELECT COUNT(*) FROM articles").fetchone()[0]

    def recent_articles(self, since: datetime) -> list[StoredArticle]:
        """Articles published since `since`, newest first."""
        rows = self._db.execute(
            "SELECT * FROM articles WHERE published_at >= ? ORDER BY published_at DESC, id",
            (to_db(since),),
        ).fetchall()
        return [_stored_article(row) for row in rows]


def _stored_article(row: sqlite3.Row) -> StoredArticle:
    tag = (
        Tag(
            category=row["tag_category"],
            country=row["tag_country"],
            importance=row["tag_importance"],
            summary=row["tag_summary"],
            story_key=row["story_key"],
            model=row["tag_model"],
            interest=row["tag_interest"] or NEUTRAL_INTEREST,
        )
        if row["tagged_at"]
        else None
    )
    score = (
        Score(
            importance=row["score_importance"],
            importance_confidence=row["score_importance_confidence"],
            category=row["score_category"],
            category_confidence=row["score_category_confidence"],
            breaking=row["score_breaking"],
        )
        if row["scored_at"]
        else None
    )
    return StoredArticle(
        id=row["id"],
        tag=tag,
        score=score,
        article=Article(
            url=row["url"],
            url_key=row["url_key"],
            source_id=row["source_id"],
            region=row["region"],
            topic=row["topic"],
            lang=row["lang"],
            title=row["title"],
            blurb=row["blurb"],
            image_url=row["image_url"],
            published_at=from_db(row["published_at"]),
        ),
    )


def _feed_state(row: sqlite3.Row) -> FeedState:
    return FeedState(
        source_id=row["source_id"],
        etag=row["etag"],
        last_modified=row["last_modified"],
        last_success_at=from_db(row["last_success_at"]) if row["last_success_at"] else None,
        last_error=row["last_error"],
        consecutive_failures=row["consecutive_failures"],
    )
