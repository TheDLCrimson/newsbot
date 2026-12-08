"""#breaking: pick stories, post or record them, and update posts as coverage grows."""

import logging
from datetime import datetime, timedelta
from typing import Any

from newsbot.config import BreakingRules, Source
from newsbot.discord_api import Bot, DiscordError
from newsbot.hot import Candidate, Story, build_stories, find_breaking
from newsbot.render import story_embed
from newsbot.store import BreakingDecision, Store

log = logging.getLogger(__name__)

COLOR = 0xD32F2F
# Posts younger than this are edited when more outlets pick the story up.
REFRESH_WINDOW = timedelta(hours=24)


def candidates(
    store: Store, sources: list[Source], rules: BreakingRules, now: datetime, mode: str
) -> list[Candidate]:
    articles = store.tagged_articles(now - timedelta(hours=rules.window_hours))
    already = store.breaking_decided(mode, now - timedelta(hours=rules.announce_once_hours))
    return find_breaking(articles, {s.id: s for s in sources}, rules, now, already)


def record_dry_run(store: Store, found: list[Candidate], now: datetime) -> None:
    for candidate in found:
        store.record_breaking(_decision(candidate, "dry-run", now, message_id=None))


async def announce(
    store: Store,
    bot: Bot,
    channel_id: str,
    sources: list[Source],
    found: list[Candidate],
    now: datetime,
) -> list[Candidate]:
    """Post each story. Recorded only once Discord accepted it, so failures retry next run."""
    by_id = {source.id: source for source in sources}
    posted = []
    for candidate in found:
        try:
            message = await bot.send(channel_id, **message_body(candidate.story, by_id))
        except DiscordError as exc:
            log.warning("posting %s to #breaking failed: %s", candidate.story.key, exc)
            continue
        store.record_breaking(_decision(candidate, "live", now, message_id=message.id))
        posted.append(candidate)
    return posted


async def refresh(
    store: Store, bot: Bot, channel_id: str, sources: list[Source], now: datetime
) -> int:
    """Edit recent posts whose story gained outlets. Returns the number of edits."""
    by_id = {source.id: source for source in sources}
    edits = 0
    for decision in store.breaking_decisions("live", now - REFRESH_WINDOW):
        if not decision.message_id:
            continue
        stories = build_stories(
            store.story_articles(decision.story_key, now - REFRESH_WINDOW * 2), by_id
        )
        if not stories or len(stories[0].outlets) <= decision.outlets:
            continue
        story = stories[0]
        try:
            await bot.edit(channel_id, decision.message_id, **message_body(story, by_id))
        except DiscordError as exc:
            log.warning("updating #breaking post %s failed: %s", decision.story_key, exc)
            continue
        store.update_breaking_outlets(decision.story_key, "live", len(story.outlets))
        edits += 1
    return edits


def message_body(story: Story, sources: dict[str, Source]) -> dict[str, Any]:
    outlets = len(story.outlets)
    coverage = f"covered by {outlets} outlets" if outlets > 1 else "1 outlet so far"
    return {
        "content": f"🚨 **Breaking** · {coverage}",
        "embeds": [story_embed(story.lead, story.articles, sources, COLOR)],
    }


def _decision(
    candidate: Candidate, mode: str, now: datetime, message_id: str | None
) -> BreakingDecision:
    story = candidate.story
    return BreakingDecision(
        story_key=story.key,
        mode=mode,
        decided_at=now,
        reason=candidate.reason,
        outlets=len(story.outlets),
        importance=story.importance,
        lead_article_id=story.lead.id,
        message_id=message_id,
    )
