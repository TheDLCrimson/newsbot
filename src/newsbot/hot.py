"""Deciding which stories are hot enough for #breaking."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

from newsbot.config import BreakingRules, Source
from newsbot.models import NEUTRAL_INTEREST, StoredArticle

# How much importance a Vietnamese article may give up and still lead a Vietnam story.
LEAD_IMPORTANCE_TOLERANCE = 0.5


@dataclass(frozen=True)
class Story:
    key: str
    articles: list[StoredArticle]
    outlets: frozenset[str]
    importance: float
    confidence: float | None  # Jev confidence behind `importance`, None if text-model only
    interest: int  # 1-5, how likely this reader is to open it; 3 when nothing is known
    breaking_probability: float | None
    editor_pick: bool
    lead: StoredArticle  # the article that represents the story when posted


@dataclass(frozen=True)
class Candidate:
    story: Story
    reason: str


def build_stories(articles: list[StoredArticle], sources: dict[str, Source]) -> list[Story]:
    """Group tagged articles by story key. Articles from disabled or removed sources are
    left out, so switching a source off also stops its stored articles from being posted."""
    groups: dict[str, list[StoredArticle]] = defaultdict(list)
    for stored in articles:
        if stored.tag and stored.importance is not None and stored.article.source_id in sources:
            groups[stored.tag.story_key].append(stored)

    stories = []
    for key, members in groups.items():
        lead = _pick_lead(members, sources)
        breaking = [s.score.breaking for s in members if s.score]
        stories.append(
            Story(
                key=key,
                articles=members,
                outlets=frozenset(outlet_of(s, sources) for s in members),
                importance=lead.importance or 0.0,
                confidence=lead.score.importance_confidence if lead.score else None,
                interest=lead.tag.interest if lead.tag else NEUTRAL_INTEREST,
                breaking_probability=max(breaking) if breaking else None,
                editor_pick=any(_is_editor_pick(s, sources) for s in members),
                lead=lead,
            )
        )
    return stories


def breaking_reason(story: Story, rules: BreakingRules) -> str | None:
    """Why the story qualifies for #breaking, or None if it does not."""
    outlets, importance = len(story.outlets), story.importance
    if outlets >= rules.min_outlets and importance >= rules.min_importance_for_coverage:
        return f"{outlets} outlets"
    probability = story.breaking_probability
    if probability is None or probability < rules.min_breaking_probability:
        return None
    if importance >= rules.importance_alone:
        return f"importance {importance:.1f}"
    if importance >= rules.importance_with_support:
        if outlets >= rules.supporting_outlets:
            return f"importance {importance:.1f} + {outlets} outlets"
        if story.editor_pick:
            return f"importance {importance:.1f} + editor pick"
    return None


def find_breaking(
    articles: list[StoredArticle],
    sources: dict[str, Source],
    rules: BreakingRules,
    now: datetime,
    already_announced: set[str],
) -> list[Candidate]:
    """Stories to announce now, strongest first, at most rules.max_per_run.

    Only articles inside the window count, so a story needs fresh coverage to qualify.
    Qualifying stories beyond the cap are not lost: they are reconsidered next run while
    they still have coverage in the window.
    """
    window = timedelta(hours=rules.window_hours)
    fresh = [s for s in articles if now - s.article.published_at <= window]
    candidates = [
        Candidate(story, reason)
        for story in build_stories(fresh, sources)
        if story.key not in already_announced
        and (reason := breaking_reason(story, rules)) is not None
    ]
    candidates.sort(key=lambda c: (c.story.importance, len(c.story.outlets)), reverse=True)
    return candidates[: rules.max_per_run]


def _pick_lead(members: list[StoredArticle], sources: dict[str, Source]) -> StoredArticle:
    """The article that represents the story.

    Normally the most important one, but a story about Vietnam leads with a Vietnamese
    outlet when one covers it about as well, so local news carries the local headline.
    """
    best = max(s.importance or 0.0 for s in members)
    close = [s for s in members if (s.importance or 0.0) >= best - LEAD_IMPORTANCE_TOLERANCE]
    about_vietnam = _majority_country(members) == "VN"
    return max(
        close,
        key=lambda s: (
            about_vietnam and s.article.lang == "vi",
            _is_editor_pick(s, sources),
            s.importance or 0.0,
            -s.article.published_at.timestamp(),
        ),
    )


def _majority_country(members: list[StoredArticle]) -> str:
    countries = Counter(s.tag.country for s in members if s.tag)
    return countries.most_common(1)[0][0] if countries else "XX"


def outlet_of(stored: StoredArticle, sources: dict[str, Source]) -> str:
    """The publisher of an article; feeds of one newsroom share it."""
    source = sources.get(stored.article.source_id)
    return source.outlet_id if source else stored.article.source_id


def _is_editor_pick(stored: StoredArticle, sources: dict[str, Source]) -> bool:
    source = sources.get(stored.article.source_id)
    return bool(source and source.editor_pick)
