"""Pipeline steps: ingest new articles, then enrich them with the models."""

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx

from newsbot.config import Source
from newsbot.fetch import FetchResult, fetch_all
from newsbot.models import StoredArticle
from newsbot.openrouter import OpenRouter, OpenRouterError
from newsbot.scoring import score_article
from newsbot.store import Store
from newsbot.tagging import tag_articles

log = logging.getLogger(__name__)

# Older items are ignored on ingest. Must stay below store.SEEN_RETENTION
# so an ignored item can never come back as "new" after its URL is forgotten.
MAX_ARTICLE_AGE = timedelta(hours=48)

# Only articles this recent are sent to the models; covers the daily briefing's 24 hours.
ENRICH_WINDOW = timedelta(hours=30)
# An article that failed this many times is skipped for good (e.g. content a model rejects).
MAX_ENRICH_ATTEMPTS = 3
TAG_BATCH_SIZE = 25
# Most work one run may take on. A run has a wall-clock budget in CI, and tagging batches
# are sequential, so an unbounded backlog runs until the job is killed and loses the lot.
# Steady state is well under this; a cold start drains over the next few hours instead.
ENRICH_LIMIT = 200
# A feed failing this many runs in a row is treated as dead rather than flaky. At one run
# an hour that is most of a morning, long enough to ride out an outlet's own downtime.
DEAD_FEED_FAILURES = 6
# Recent stories sent with each batch so articles about them reuse the same key.
KNOWN_STORIES_WINDOW = timedelta(hours=36)
KNOWN_STORIES_LIMIT = 200
SCORE_CONCURRENCY = 8


@dataclass
class IngestReport:
    results: list[FetchResult]
    new_by_source: dict[str, int]
    skipped_old: int
    pruned_articles: int
    pruned_seen: int
    dead: dict[str, int] = field(default_factory=dict)  # source id -> runs failed in a row

    @property
    def total_new(self) -> int:
        return sum(self.new_by_source.values())

    @property
    def failed(self) -> list[FetchResult]:
        return [result for result in self.results if result.error]

    @property
    def healthy(self) -> bool:
        """False when the run should be reported as a failure, not a success."""
        return not self.dead and len(self.failed) < len(self.results)


async def ingest(
    store: Store, sources: list[Source], now: datetime, client: httpx.AsyncClient
) -> IngestReport:
    states = {state.source_id: state for state in store.feed_states()}
    results = await fetch_all(client, sources, states, now)

    new_by_source: dict[str, int] = {}
    skipped_old = 0
    # An article listed in several feeds is credited to the first one stored.
    # Editor-curated feeds go first so that signal is not lost to a generic feed.
    for result in sorted(results, key=lambda r: not r.source.editor_pick):
        source_id = result.source.id
        if result.error:
            store.record_fetch_failure(source_id, result.error, now)
            continue
        store.record_fetch_success(source_id, result.etag, result.last_modified, now)
        fresh = [a for a in result.articles if now - a.published_at <= MAX_ARTICLE_AGE]
        skipped_old += len(result.articles) - len(fresh)
        new_by_source[source_id] = len(store.add_new(fresh, now))

    pruned_articles, pruned_seen = store.prune(now)
    dead = {
        state.source_id: state.consecutive_failures
        for state in store.feed_states()
        if state.consecutive_failures >= DEAD_FEED_FAILURES
        and state.source_id in {source.id for source in sources}
    }
    return IngestReport(results, new_by_source, skipped_old, pruned_articles, pruned_seen, dead)


@dataclass
class EnrichReport:
    tagged: int = 0
    tag_failed: int = 0
    scored: int = 0
    score_failed: int = 0
    cost: float = 0.0


async def enrich(
    store: Store,
    client: OpenRouter,
    text_models: list[str],
    scoring_model: str,
    source_names: dict[str, str],
    now: datetime,
    reader_interests: str = "",
) -> EnrichReport:
    """Tag and score pending articles. The two model calls are independent and run together.

    `reader_interests` personalizes tagging only. Scoring stays impersonal: its output
    drives #breaking, whose thresholds are calibrated against unbiased importance.
    """
    report = EnrichReport()
    await asyncio.gather(
        _tag_pending(store, client, text_models, source_names, now, report, reader_interests),
        _score_pending(store, client, scoring_model, source_names, now, report),
    )
    return report


async def _tag_pending(
    store: Store,
    client: OpenRouter,
    models: list[str],
    source_names: dict[str, str],
    now: datetime,
    report: EnrichReport,
    reader_interests: str,
) -> None:
    pending = store.untagged(now - ENRICH_WINDOW, MAX_ENRICH_ATTEMPTS, ENRICH_LIMIT)
    batches = (len(pending) + TAG_BATCH_SIZE - 1) // TAG_BATCH_SIZE
    log.info("tagging %d articles in %d batches", len(pending), batches)
    # Batches run in order, each seeing the stories the previous ones created.
    for number, start in enumerate(range(0, len(pending), TAG_BATCH_SIZE), start=1):
        batch = pending[start : start + TAG_BATCH_SIZE]
        known = store.known_stories(now - KNOWN_STORIES_WINDOW, KNOWN_STORIES_LIMIT)
        try:
            tags, usages = await tag_articles(
                client, models, batch, source_names, known, reader_interests
            )
        except OpenRouterError as exc:
            log.warning("tagging batch of %d failed: %s", len(batch), exc)
            tags, usages = {}, []
        store.save_tags(tags, now)
        failed = [stored.id for stored in batch if stored.id not in tags]
        store.record_failed_attempts("tag", failed)
        report.tagged += len(tags)
        report.tag_failed += len(failed)
        report.cost += sum(usage.cost for usage in usages)
        log.info("tagged batch %d/%d (%d articles)", number, batches, len(tags))


async def _score_pending(
    store: Store,
    client: OpenRouter,
    model: str,
    source_names: dict[str, str],
    now: datetime,
    report: EnrichReport,
) -> None:
    limit = asyncio.Semaphore(SCORE_CONCURRENCY)

    async def score_one(stored: StoredArticle) -> None:
        async with limit:
            try:
                score, usage = await score_article(
                    client, model, stored, source_names.get(stored.article.source_id, "")
                )
            except OpenRouterError as exc:
                log.warning("scoring article %d failed: %s", stored.id, exc)
                store.record_failed_attempts("score", [stored.id])
                report.score_failed += 1
                return
        store.save_score(stored.id, score, now)
        report.scored += 1
        report.cost += usage.cost

    pending = store.unscored(now - ENRICH_WINDOW, MAX_ENRICH_ATTEMPTS, ENRICH_LIMIT)
    log.info("scoring %d articles", len(pending))
    await asyncio.gather(*(score_one(stored) for stored in pending))
