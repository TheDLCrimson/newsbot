"""Decision model step (Jev): importance, category and breaking probability per article."""

from typing import Any

from newsbot.models import Score, StoredArticle
from newsbot.openrouter import OpenRouter, OpenRouterError, Usage
from newsbot.rubric import CATEGORIES, IMPORTANCE_LEVELS, READER

_QUESTIONS: dict[str, Any] = {
    "importance": {
        "type": "score",
        "instructions": f"How important is this news story for {READER}?",
        "criteria": IMPORTANCE_LEVELS,
    },
    "category": {
        "type": "choice",
        "instructions": "Which category does this news story belong to?",
        "criteria": CATEGORIES,
    },
    "breaking": {
        "type": "noul",
        "instructions": (
            f"Is this breaking news that {READER} would want pushed to their phone within the hour?"
        ),
        "criteria": {
            "true": "A major, fresh, time-sensitive event",
            "false": "Routine, niche, evergreen or not time-sensitive",
        },
    },
}


async def score_article(
    client: OpenRouter, model: str, stored: StoredArticle, source_name: str
) -> tuple[Score, Usage]:
    article = stored.article
    state = {
        "source": source_name,
        "outlet": "Vietnamese" if article.region == "vn" else "international",
        "title": article.title,
        "blurb": article.blurb,
    }
    answers, usage = await client.decide(model, state, _QUESTIONS)
    try:
        importance, category = answers["importance"], answers["category"]
        score = Score(
            importance=1.0 + float(importance["score"]),
            importance_confidence=float(importance.get("confidence", 0)),
            category=str(category["choice"]),
            category_confidence=float(category.get("confidence", 0)),
            breaking=float(answers["breaking"]["noul"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise OpenRouterError(f"{model}: malformed answer: {exc!r}") from exc
    return score, usage
