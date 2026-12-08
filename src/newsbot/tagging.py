"""Text model step: category, country, importance, English summary and story key."""

import json
import logging
import re
from typing import Any

from pydantic import BaseModel, ValidationError

from newsbot.models import StoredArticle, Tag
from newsbot.openrouter import OpenRouter, OpenRouterError, Usage
from newsbot.rubric import CATEGORIES, IMPORTANCE_LEVELS, READER

log = logging.getLogger(__name__)

SUMMARY_MAX_CHARS = 300

_SYSTEM_PROMPT = f"""You tag news articles for a daily news briefing read by {READER}.
Articles may be in Vietnamese or English. Always answer in English.

For each article return:
- id: the article's id, unchanged.
- category: one of
{chr(10).join(f"  - {name}: {meaning}" for name, meaning in CATEGORIES.items())}
- country: ISO 3166-1 alpha-2 code of the country the story is mainly about (VN, US, CN...).
  Use XX when it is global or not about one country.
- importance: an integer from 1 to 5, judged for that reader:
{chr(10).join(f"  {n}. {level}" for n, level in enumerate(IMPORTANCE_LEVELS, start=1))}
  Most articles are 1 or 2. Use 4 and 5 rarely.
- interest: an integer from 1 to 5 for how likely THIS reader is to open the article,
  which is a different question from how important it is: a routine patch note for a game
  they follow can be a 4, a foreign election result a 2. reader_interests records what
  they reacted to in recent briefings; when it is empty, judge from the reader alone.
  Use 3 when nothing pulls either way.
- summary: one or two plain sentences, at most 40 words, using only facts in the title and
  blurb. No hype, no opinions.
- story_key: 3 to 6 lowercase English words joined by hyphens that name the underlying
  event, e.g. "sjc-gold-price-record-high".
  Articles about the same event share one key, even from different outlets, in different
  languages, or from different angles: "Fed cuts rates by 0.5%" and "Stocks rally after
  the Fed cut" are one event. Different events that share a company or topic get
  different keys: "Apple launches new iPhone" and "Flaw found in new iPhone battery" are
  two events.
  known_stories lists events already seen in earlier batches. If an article is about one
  of them, reuse its story_key exactly instead of inventing a new one.

Return every article exactly once."""

_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["articles"],
    "properties": {
        "articles": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "id",
                    "category",
                    "country",
                    "importance",
                    "interest",
                    "summary",
                    "story_key",
                ],
                "properties": {
                    "id": {"type": "integer"},
                    "category": {"type": "string", "enum": list(CATEGORIES)},
                    "country": {"type": "string"},
                    "importance": {"type": "integer", "enum": [1, 2, 3, 4, 5]},
                    "interest": {"type": "integer", "enum": [1, 2, 3, 4, 5]},
                    "summary": {"type": "string"},
                    "story_key": {"type": "string"},
                },
            },
        }
    },
}


class _RawTag(BaseModel):
    id: int
    category: str
    country: str
    importance: int
    interest: int
    summary: str
    story_key: str


async def tag_articles(
    client: OpenRouter,
    models: list[str],
    articles: list[StoredArticle],
    source_names: dict[str, str],
    known_stories: dict[str, str],
    reader_interests: str = "",
) -> tuple[dict[int, Tag], list[Usage]]:
    """Tag a batch, trying `models` in order until every article has a valid tag.

    Fallback happens here, not in OpenRouter: a model can answer "successfully" with an
    empty or broken list, which only our validation catches. Articles still untagged after
    the last model are left out; raises only if nothing at all could be tagged.
    `known_stories` maps story keys from earlier batches to one summary of that story.
    `reader_interests` is the reaction profile from feedback.py, empty until it exists.
    """
    tags: dict[int, Tag] = {}
    usages: list[Usage] = []
    errors: list[str] = []
    for model in models:
        remaining = [stored for stored in articles if stored.id not in tags]
        if not remaining:
            break
        try:
            got, usage = await _tag_with(
                client, model, remaining, source_names, known_stories, reader_interests
            )
        except OpenRouterError as exc:
            log.warning("tagging with %s failed: %s", model, exc)
            errors.append(str(exc))
            continue
        usages.append(usage)
        tags.update(got)
        # Otherwise a model that quietly answers for only part of the batch looks healthy:
        # from 2026-10-17 DeepSeek tagged 1 of 25 and the fallback absorbed it for days.
        if len(got) < len(remaining):
            log.warning("tagging with %s covered %d of %d", model, len(got), len(remaining))
    if not tags:
        raise OpenRouterError("; ".join(errors) or "no models configured")
    return tags, usages


async def _tag_with(
    client: OpenRouter,
    model: str,
    articles: list[StoredArticle],
    source_names: dict[str, str],
    known_stories: dict[str, str],
    reader_interests: str,
) -> tuple[dict[int, Tag], Usage]:
    payload = {
        "reader_interests": reader_interests,
        "known_stories": [
            {"story_key": key, "summary": summary} for key, summary in known_stories.items()
        ],
        "articles": [
            {
                "id": stored.id,
                "source": source_names.get(stored.article.source_id, stored.article.source_id),
                "title": stored.article.title,
                "blurb": stored.article.blurb,
            }
            for stored in articles
        ],
    }
    data, usage = await client.chat_json(
        model, _SYSTEM_PROMPT, json.dumps(payload, ensure_ascii=False), "article_tags", _SCHEMA
    )
    wanted = {stored.id for stored in articles}
    tags: dict[int, Tag] = {}
    items = data.get("articles")
    for item in items if isinstance(items, list) else []:
        try:
            raw = _RawTag.model_validate(item)
        except ValidationError:
            continue
        tag = _normalize(raw, usage.model)
        if raw.id in wanted and raw.id not in tags and tag.summary and tag.story_key:
            tags[raw.id] = tag
    if not tags:
        raise OpenRouterError(f"{model}: returned no usable tags")
    return tags, usage


def _normalize(raw: _RawTag, model: str) -> Tag:
    country = raw.country.strip().upper()
    return Tag(
        category=raw.category if raw.category in CATEGORIES else "other",
        country=country if re.fullmatch(r"[A-Z]{2}", country) else "XX",
        importance=min(max(raw.importance, 1), 5),
        interest=min(max(raw.interest, 1), 5),
        summary=" ".join(raw.summary.split())[:SUMMARY_MAX_CHARS],
        story_key=_slug(raw.story_key),
        model=model,
    )


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:80]
