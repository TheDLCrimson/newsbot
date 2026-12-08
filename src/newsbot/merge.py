"""Merging story keys that name the same event.

Tagging runs in hourly batches and the text model sometimes gives a later article about an
event a fresh key instead of reusing the known one. On 2026-09-23 that split the Xbox
restructuring and the FTSE upgrade into several stories, which then showed up twice in the
briefing and undercounted coverage for #breaking. After each run's tagging, this pass checks
the stories that just got articles against the recent ones and folds duplicates together.

Two stages, because a wrong merge is worse than a missed one (it inflates coverage, which is
what triggers #breaking):
1. the text model proposes matches (good recall, but asked to group all recent stories it
   proposed ~40 pairs per run, nearly all merely the same topic, such as a UN General
   Assembly preview matched with a speech there);
2. Jev verifies each proposed pair. It scored every same-topic pair at or below 0.11 and most
   same-event pairs above 0.8, so pairs below MIN_SAME_EVENT_PROBABILITY are not merged, and
   are remembered so they are not checked again.
"""

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from newsbot.config import Source
from newsbot.hot import Story, build_stories
from newsbot.openrouter import OpenRouter, OpenRouterError
from newsbot.store import Store

log = logging.getLogger(__name__)

MERGE_WINDOW = timedelta(hours=36)
# Only stories that could reach the briefing or #breaking are worth a model's attention.
MIN_IMPORTANCE = 2.5
MAX_EXISTING = 80
MIN_SAME_EVENT_PROBABILITY = 0.5

_SYSTEM_PROMPT = """You match new news stories to existing ones.
Each story has a story_key, a headline (Vietnamese or English) and an English summary.
new_stories just arrived; existing_stories were seen in the last day and a half.

For each new story that reports the same event as an existing story, return the pair.
Same event means the same underlying happening, even from different outlets, languages or
angles: "Fed cuts rates by 0.5%" and "Stocks rally after the Fed cut" are one event.
Different events that share a company, place, person or topic are not a match:
"Apple launches new iPhone" and "Flaw found in new iPhone battery" are two events, and a
preview of a summit is not the same event as a speech given at it.

Most new stories match nothing. Return only matches you are sure about, possibly none."""

_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["matches"],
    "properties": {
        "matches": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["new_key", "existing_key"],
                "properties": {"new_key": {"type": "string"}, "existing_key": {"type": "string"}},
            },
        }
    },
}

_SAME_EVENT_QUESTION: dict[str, Any] = {
    "same_event": {
        "type": "noul",
        "instructions": "Do `story_a` and `story_b` report the same specific happening?",
        "criteria": {
            "true": "Both report one specific happening, possibly from different angles or outlets",
            "false": "Different happenings, even if they share a topic, place, company or person",
        },
    }
}


@dataclass
class MergeReport:
    new_stories: int = 0
    proposed: int = 0  # pairs the text model proposed
    known_different: int = 0  # proposed pairs Jev already rejected in an earlier run
    merged_keys: int = 0  # pairs Jev confirmed and that were merged
    cost: float = 0.0


async def merge_duplicate_stories(
    store: Store,
    client: OpenRouter,
    models: list[str],
    verify_model: str,
    sources: list[Source],
    now: datetime,
    new_since: datetime,
) -> MergeReport:
    """Match stories tagged since `new_since` against recent ones and merge confirmed pairs."""
    by_id = {source.id: source for source in sources}
    eligible = {
        story.key: story
        for story in build_stories(store.tagged_articles(now - MERGE_WINDOW), by_id)
        if story.importance >= MIN_IMPORTANCE
    }
    new_keys = store.story_keys_tagged_since(new_since) & eligible.keys()
    report = MergeReport(new_stories=len(new_keys))
    if not new_keys or len(eligible) < 2:
        return report

    ranked = sorted(eligible.values(), key=lambda s: s.importance, reverse=True)
    existing = ranked[:MAX_EXISTING]
    existing += [eligible[key] for key in new_keys if eligible[key] not in existing]
    payload = {
        "new_stories": [{"story_key": key, **_describe(eligible[key])} for key in sorted(new_keys)],
        "existing_stories": [{"story_key": s.key, **_describe(s)} for s in existing],
    }
    data = await _ask(client, models, payload, report)
    if data is None:
        return report

    announced = store.announced_story_keys()
    renamed: dict[str, str] = {}
    for new_key, existing_key in _valid_pairs(data.get("matches"), new_keys, eligible.keys()):
        a, b = renamed.get(new_key, new_key), renamed.get(existing_key, existing_key)
        if a == b:
            continue
        report.proposed += 1
        if store.merge_rejected(a, b):
            report.known_different += 1
            continue
        try:
            probability, cost = await _same_event(client, verify_model, eligible[a], eligible[b])
        except OpenRouterError as exc:
            log.warning("verifying %s = %s failed: %s", a, b, exc)
            continue
        report.cost += cost
        if probability < MIN_SAME_EVENT_PROBABILITY:
            store.record_merge_rejection(a, b, now)
            log.info("kept %s apart from %s (p=%.2f)", a, b, probability)
            continue
        canonical, other = sorted((a, b), key=lambda k: _canonical_rank(eligible[k], announced))
        store.merge_story_keys(canonical, [other])
        # Later pairs may still name the folded key, directly or through an earlier merge.
        for key, target in renamed.items():
            if target == other:
                renamed[key] = canonical
        renamed[other] = canonical
        report.merged_keys += 1
        log.info("merged %s into %s (p=%.2f)", other, canonical, probability)
    return report


async def _ask(
    client: OpenRouter, models: list[str], payload: dict[str, Any], report: MergeReport
) -> dict[str, Any] | None:
    for model in models:
        try:
            data, usage = await client.chat_json(
                model,
                _SYSTEM_PROMPT,
                json.dumps(payload, ensure_ascii=False),
                "story_matches",
                _SCHEMA,
            )
        except OpenRouterError as exc:
            log.warning("matching stories with %s failed: %s", model, exc)
            continue
        report.cost += usage.cost
        return data
    return None


def _valid_pairs(matches: Any, new_keys: set[str], known: Any) -> list[tuple[str, str]]:
    pairs = []
    for match in matches if isinstance(matches, list) else []:
        if not isinstance(match, dict):
            continue
        new_key, existing_key = match.get("new_key"), match.get("existing_key")
        if new_key in new_keys and existing_key in known and new_key != existing_key:
            pairs.append((new_key, existing_key))
    return list(dict.fromkeys(pairs))


async def _same_event(client: OpenRouter, model: str, a: Story, b: Story) -> tuple[float, float]:
    state = {"story_a": _describe(a), "story_b": _describe(b)}
    answers, usage = await client.decide(model, state, _SAME_EVENT_QUESTION)
    try:
        return float(answers["same_event"]["noul"]), usage.cost
    except (KeyError, TypeError, ValueError) as exc:
        raise OpenRouterError(f"{model}: malformed answer: {exc!r}") from exc


def _describe(story: Story) -> dict[str, str]:
    return {
        "headline": story.lead.article.title,
        "summary": story.lead.tag.summary if story.lead.tag else "",
    }


def _canonical_rank(story: Story, announced: set[str]) -> tuple[bool, int, float]:
    """The surviving key: one already announced to #breaking (so it is not announced again),
    then the one with the most articles, then the oldest."""
    first_seen = min(a.article.published_at for a in story.articles).timestamp()
    return (story.key not in announced, -len(story.articles), first_seen)
