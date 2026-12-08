"""The daily briefing: one standing forum post per section, so readers can follow only the
categories they care about.

Layout inside each post, top to bottom:
  the card (the post's first message, the same every day)
  then for each day:
    a header, later edited to link the list
    one message per story
    the list: every line jumps to that story's message above
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from newsbot.config import ReactionRules, Source
from newsbot.discord_api import Bot, DiscordError, Message, jump_url
from newsbot.feedback import seed
from newsbot.hot import Story, build_stories, outlet_of
from newsbot.models import NEUTRAL_INTEREST
from newsbot.render import SummaryLine, story_embed, summary_messages
from newsbot.store import Briefing, BriefingItem, BriefingPost, Store
from newsbot.timeutil import VN_TZ, vn_day

log = logging.getLogger(__name__)

BRIEFING_WINDOW = timedelta(hours=24)
# From this time of the Vietnam day the briefing is due, in time for a 7am read. Every
# hourly run checks rather than one dedicated cron, because GitHub fired that cron between
# 08:34 and 10:56 every day from 2026-10-11 to 10-20, and posting twice is already a no-op.
DUE_AT = time(6, 50)
# Stories weaker than this are left out even when a section has room.
MIN_HOTNESS = 3.0
MIN_SECTION_IMPORTANCE = 2.0
# A story placed in a briefing is not placed again for this long. Its articles stay in
# the 24 hour window for a second morning, and without this the same headline and summary
# would be posted again as though it were new. A genuinely developing event earns a new
# story key as it develops, and anything urgent goes to #breaking regardless.
REBRIEF_BLOCK_DAYS = 3
# Weight of the reader's interest in ranking, 0.25 per point away from neutral.
# At the extremes that is ±0.5: exactly what one more outlet covering a story is worth.
INTEREST_WEIGHT = 0.25


@dataclass(frozen=True)
class Section:
    key: str
    title: str
    color: int
    limit: int
    accepts: Callable[[Story], bool]
    min_score: float


def _country(story: Story) -> str:
    return story.lead.tag.country if story.lead.tag else "XX"


def _category(story: Story) -> str:
    return story.lead.tag.category if story.lead.tag else "other"


# Order matters: each story appears once, in the first section that takes it.
SECTIONS = [
    Section("hot-vn", "🔥 Hot in Vietnam", 0xE53935, 6, lambda s: _country(s) == "VN", MIN_HOTNESS),
    Section(
        "hot-world",
        "🌏 Hot around the world",
        0x1E88E5,
        6,
        lambda s: _country(s) != "VN",
        MIN_HOTNESS,
    ),
    Section(
        "finance",
        "💰 Finance & markets",
        0x43A047,
        5,
        lambda s: _category(s) == "finance",
        MIN_SECTION_IMPORTANCE,
    ),
    Section(
        "tech",
        "💻 Tech & science",
        0x8E24AA,
        5,
        lambda s: _category(s) in {"tech", "science"},
        MIN_SECTION_IMPORTANCE,
    ),
    Section(
        "games",
        "🎮 Games",
        0xFB8C00,
        5,
        lambda s: _category(s) == "games",
        MIN_SECTION_IMPORTANCE,
    ),
]
SECTIONS_BY_KEY = {section.key: section for section in SECTIONS}


def relevance(story: Story) -> float:
    """Importance nudged by how likely this reader is to open the story.

    Capped at one outlet's worth of ranking weight (±0.5) on purpose: the reaction profile
    reorders the briefing, it does not decide what belongs in it. A story nobody has shown
    interest in still outranks a well-liked trifle.
    """
    return story.importance + INTEREST_WEIGHT * (story.interest - NEUTRAL_INTEREST)


def hotness(story: Story) -> float:
    """Relevance plus a bonus for each extra outlet covering the story (up to 4 extra)."""
    return relevance(story) + 0.5 * (min(len(story.outlets), 5) - 1)


def compose(stories: list[Story], already_briefed: set[str] | None = None) -> list[BriefingItem]:
    """Pick and order the day's stories. Hot sections rank by hotness, topics by importance.

    `already_briefed` is dropped outright: a reader who saw it yesterday does not want it
    presented as today's news.
    """
    ranked = sorted(stories, key=lambda s: (hotness(s), s.importance), reverse=True)
    used: set[str] = set(already_briefed or ())
    items: list[BriefingItem] = []
    for section in SECTIONS:
        score = hotness if section.key.startswith("hot") else relevance
        eligible = [
            story
            for story in sorted(ranked, key=score, reverse=True)
            if story.key not in used and section.accepts(story)
        ]
        picked = [story for story in eligible if score(story) >= section.min_score]
        picked = picked[: section.limit]
        for story in picked:
            used.add(story.key)
            items.append(BriefingItem(len(items), section.key, story.key, story.lead.id))
    return items


def rebrief_cutoff(now: datetime) -> str:
    return vn_day(now - timedelta(days=REBRIEF_BLOCK_DAYS))


def thread_name(section: Section, items: list[BriefingItem], now: datetime) -> str:
    """The standing post's title, rewritten each day so the forum shows what is fresh."""
    date = now.astimezone(VN_TZ).strftime("%a %d/%m/%Y")
    return f"{section.title} · {len(items)} stories · {date}"


def is_due(now: datetime) -> bool:
    return now.astimezone(VN_TZ).time() >= DUE_AT


async def post_briefing(
    store: Store,
    bot: Bot,
    channel_id: str,
    sources: list[Source],
    now: datetime,
    rules: ReactionRules | None = None,
) -> str:
    """Add today's briefing to each section's standing post, or finish a half-posted day.

    Each section keeps one forum post for good. A day is appended to it as a header
    message, its stories, and the list, and the post is retitled with today's date.
    """
    by_id = {source.id: source for source in sources}
    day = vn_day(now)
    briefing = store.briefing(day)
    if briefing and briefing.finished:
        return f"briefing for {day} already posted"
    if briefing is None:
        stories = build_stories(store.tagged_articles(now - BRIEFING_WINDOW), by_id)
        items = compose(stories, store.briefed_story_keys(rebrief_cutoff(now)))
        if not items:
            return "no stories to post"
        store.create_briefing(day, items, now)
        briefing = store.briefing(day)
        assert briefing is not None

    rules = rules or ReactionRules()
    guild_id = await bot.guild_of(channel_id)
    for key in dict.fromkeys(item.section for item in briefing.items):
        await _post_section(
            store, bot, channel_id, by_id, guild_id, briefing, SECTIONS_BY_KEY[key], now, rules
        )
    store.finish_briefing(day, now)
    posts = len({item.section for item in briefing.items})
    return f"posted briefing for {day}: {len(briefing.items)} stories in {posts} posts"


async def _post_section(
    store: Store,
    bot: Bot,
    channel_id: str,
    by_id: dict[str, Source],
    guild_id: str,
    briefing: Briefing,
    section: Section,
    now: datetime,
    rules: ReactionRules,
) -> None:
    post = briefing.posts.get(section.key, BriefingPost(section.key))
    if post.summary_posted:
        return
    items = [item for item in briefing.items if item.section == section.key]

    title = thread_name(section, items, now)
    header = f"{_intro(section, items, now)}\nToday's list is at the bottom."
    thread_id = post.thread_id
    if thread_id is None:
        # Resume into the standing post when there is one, so a crashed day does not
        # strand today's messages in a second post.
        standing = store.section_thread(section.key)
        if standing is None:
            opened = await bot.start_post(channel_id, name=title, content=card_text(section))
            thread_id = opened.channel_id
            store.set_section_thread(section.key, thread_id, now)
        else:
            thread_id = standing
            await _retitle(bot, thread_id, title)
            await _refresh_card(bot, thread_id, section)
        starter_id = (await bot.send(thread_id, content=header)).id
        post = BriefingPost(section.key, thread_id, starter_id)
        store.set_briefing_thread(briefing.day, section.key, thread_id, starter_id)

    lines: list[SummaryLine] = []
    for item in items:
        articles = store.story_articles(item.story_key, now - BRIEFING_WINDOW * 2)
        lead = next((a for a in articles if a.id == item.lead_article_id), None)
        if lead is None:
            log.warning("briefing item %s lost its lead article, skipping", item.story_key)
            continue
        if item.message_id and item.channel_id:
            message = Message(item.message_id, item.channel_id)
        else:
            message = await bot.send(
                thread_id, embeds=[story_embed(lead, articles, by_id, section.color)]
            )
            store.set_briefing_item_message(
                briefing.day, item.position, message.id, message.channel_id
            )
        # The answer buttons, so reacting is one tap. See feedback.py.
        await seed(bot, message.channel_id, message.id, rules)
        lines.append(
            SummaryLine(
                title=lead.article.title,
                jump_url=jump_url(guild_id, message),
                country=lead.tag.country if lead.tag else "XX",
                outlets=len({outlet_of(article, by_id) for article in articles}),
            )
        )

    first_summary: Message | None = None
    for embeds in summary_messages([(section.title, section.color, lines)]) if lines else []:
        sent = await bot.send(thread_id, content="## 📋 In this post", embeds=embeds)
        first_summary = first_summary or sent
    # Marked done as soon as the summary is out, so a rerun can never post it twice.
    store.finish_briefing_post(briefing.day, section.key, now)

    if first_summary and post.starter_message_id:
        link = f"📋 [Jump to the list]({jump_url(guild_id, first_summary)})"
        await bot.edit(
            thread_id, post.starter_message_id, content=f"{_intro(section, items, now)}\n{link}"
        )


async def _retitle(bot: Bot, thread_id: str, title: str) -> None:
    """Best effort: a stale title is not worth losing a briefing over."""
    try:
        await bot.rename_post(thread_id, title)
    except DiscordError as exc:
        log.warning("could not retitle %s: %s", thread_id, exc)


def card_text(section: Section) -> str:
    """A standing post's first message, which the forum list shows under its title. The post
    lasts for good, so this describes it rather than one day, and holds no masked link: the
    list shows those as raw text."""
    return f"**{section.title}**\nA new briefing every morning. The newest is at the bottom."


async def _refresh_card(bot: Bot, thread_id: str, section: Section) -> None:
    """Best effort, like the title. A forum post's first message shares the thread's id."""
    try:
        await bot.edit(thread_id, thread_id, content=card_text(section))
    except DiscordError as exc:
        log.warning("could not refresh the card of %s: %s", thread_id, exc)


def _intro(section: Section, items: list[BriefingItem], now: datetime) -> str:
    date = now.astimezone(VN_TZ).strftime("%A %d/%m/%Y")
    # <t:unix:t> renders as a short clock time in each reader's own timezone.
    return (
        f"**{section.title} · {date}**\n"
        f"{len(items)} stories from the 24 hours up to <t:{int(now.timestamp())}:t>."
    )
