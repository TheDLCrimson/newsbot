"""What the reader actually reads, learned from their reactions to the briefing.

The loop: the bot seeds 👍 and 👎 on every story it posts, so answering is one tap; each
hourly run reads the recent posts back and records the counts; the profile built from
those counts goes into the tagging prompt, which returns a per-article `interest` that
nudges the next briefing's ranking.

The profile only ever nudges. It never reaches #breaking, which answers "is this urgent",
not "would you enjoy it", and it is bounded in briefing.py to one outlet's worth of
ranking weight, so a few taps cannot bury an important story.
"""

import logging
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from newsbot.config import ReactionRules
from newsbot.discord_api import Bot, DiscordError
from newsbot.store import Reaction, Store
from newsbot.timeutil import vn_day

log = logging.getLogger(__name__)

TITLE_CHARS = 80


@dataclass(frozen=True, slots=True)
class Taste:
    """A reader's revealed preferences, recent first."""

    liked: list[tuple[str, int]]  # category, times reacted to positively
    skipped: list[tuple[str, int]]
    liked_titles: list[str]
    skipped_titles: list[str]
    signals: int


async def collect(
    store: Store,
    bot: Bot,
    rules: ReactionRules,
    now: datetime,
    reader_id: str | None = None,
) -> int:
    """Read reactions off the recent briefing posts and store them. Returns rows recorded.

    One request per forum post, not per story: a post's messages come back with their
    reactions attached. A post older than `collect_days` is never re-read, so a very late
    reaction is missed; the profile is about habits, not about any one story.

    With `reader_id`, only that person's taps count, which needs one extra request per
    reacted emoji because a message carries only a total. Almost nothing is reacted to, so
    that is a handful of requests. Without it every member's reactions count.
    """
    since = vn_day(now - timedelta(days=rules.collect_days))
    positive = {_emoji_key(e) for e in rules.positive}
    negative = {_emoji_key(e) for e in rules.negative}

    rows: list[Reaction] = []
    for day, briefing in store.posted_days(since):
        by_message = {item.message_id: item for item in briefing.items if item.message_id}
        for post in briefing.posts.values():
            if post.thread_id is None:
                continue
            try:
                messages = await bot.messages(post.thread_id)
            except DiscordError as exc:
                log.warning("could not read %s %s: %s", day, post.section, exc)
                continue
            for message in messages:
                item = by_message.get(str(message.get("id")))
                if item is None:
                    continue
                liked, skipped = await _count(
                    bot,
                    post.thread_id,
                    str(message.get("id")),
                    message.get("reactions") or [],
                    positive,
                    negative,
                    reader_id,
                )
                if not liked and not skipped:
                    continue
                article = store.article(item.lead_article_id)
                if article is None or article.tag is None:
                    continue  # pruned; any row recorded earlier stays as it was
                rows.append(
                    Reaction(
                        day=day,
                        position=item.position,
                        story_key=item.story_key,
                        category=article.tag.category,
                        country=article.tag.country,
                        title=article.article.title,
                        positive=liked,
                        negative=skipped,
                    )
                )
    return store.record_reactions(rows, now)


async def seed(bot: Bot, channel_id: str, message_id: str, rules: ReactionRules) -> None:
    """Put the answer buttons on a story. Best effort: the briefing matters more than this."""
    for emoji in rules.seed:
        try:
            await bot.add_reaction(channel_id, message_id, emoji)
        except DiscordError as exc:
            log.warning("could not seed %s on %s: %s", emoji, message_id, exc)
            return


def taste(store: Store, rules: ReactionRules, now: datetime) -> Taste | None:
    """The reader's profile, or None while there is too little of it to trust."""
    since = vn_day(now - timedelta(days=rules.profile_days))
    rows = [r for r in store.reactions(since) if r.signal]
    if len(rows) < rules.min_signals:
        return None
    liked = Counter(r.category for r in rows if r.signal > 0)
    skipped = Counter(r.category for r in rows if r.signal < 0)
    return Taste(
        liked=liked.most_common(rules.max_topics),
        skipped=skipped.most_common(rules.max_topics),
        liked_titles=[_short(r.title) for r in rows if r.signal > 0][: rules.max_headlines],
        skipped_titles=[_short(r.title) for r in rows if r.signal < 0][: rules.max_headlines],
        signals=len(rows),
    )


def profile_text(profile: Taste | None) -> str:
    """The profile as one line for the tagging prompt. Empty when there is nothing to say."""
    if profile is None:
        return ""
    parts = []
    if profile.liked:
        parts.append("opens " + _topics(profile.liked))
    if profile.skipped:
        parts.append("skips " + _topics(profile.skipped))
    if profile.liked_titles:
        parts.append("recently opened: " + "; ".join(profile.liked_titles))
    if profile.skipped_titles:
        parts.append("recently skipped: " + "; ".join(profile.skipped_titles))
    return ", ".join(parts)


def _topics(counts: list[tuple[str, int]]) -> str:
    return ", ".join(f"{name} ({times})" for name, times in counts)


def _short(title: str) -> str:
    title = " ".join(title.split())
    return title if len(title) <= TITLE_CHARS else title[: TITLE_CHARS - 1] + "…"


async def _count(
    bot: Bot,
    channel_id: str,
    message_id: str,
    reactions: list[dict[str, Any]],
    positive: set[str],
    negative: set[str],
    reader_id: str | None,
) -> tuple[int, int]:
    """Split a message's reactions into liked and skipped, ignoring the bot's own seeds."""
    liked = skipped = 0
    for reaction in reactions:
        raw = str((reaction.get("emoji") or {}).get("name") or "")
        name = _emoji_key(raw)
        if name not in positive and name not in negative:
            continue
        # `me` is the bot's seed reaction, which is an invitation, not an answer.
        count = int(reaction.get("count") or 0) - (1 if reaction.get("me") else 0)
        if count <= 0:
            continue
        if reader_id is not None:
            try:
                count = (
                    1 if reader_id in await bot.reaction_users(channel_id, message_id, raw) else 0
                )
            except DiscordError as exc:
                log.warning("could not read who reacted %s on %s: %s", raw, message_id, exc)
                continue
            if count == 0:
                continue
        if name in positive:
            liked += count
        else:
            skipped += count
    return liked, skipped


def _emoji_key(name: str) -> str:
    """Compare emoji without the variation selector: ❤️ and ❤ are the same reaction."""
    return name.replace("️", "")
