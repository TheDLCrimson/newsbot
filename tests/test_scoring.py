from typing import Any

import httpx
import pytest
from fakes import FakeOpenRouter
from test_tagging import ARTICLES

from newsbot.rubric import CATEGORIES, IMPORTANCE_LEVELS
from newsbot.scoring import score_article

# Shape of a real Jev 1.13 answer through OpenRouter's decisions endpoint.
JEV_ANSWER = {
    "model": "typesafe/jev-1.13-20260917",
    "answers": {
        "importance": {"type": "score", "score": 2.9, "confidence": 0.72},
        "category": {"type": "choice", "choice": "politics", "confidence": 0.95},
        "breaking": {"type": "noul", "noul": 0.26},
    },
    "usage": {"input_tokens": 950, "output_tokens": 120, "cost": 3.99e-05},
}


async def test_maps_jev_answers_to_score() -> None:
    def on_post(path: str, body: dict[str, Any]) -> httpx.Response:
        return httpx.Response(200, json=JEV_ANSWER)

    fake = FakeOpenRouter(on_post)
    http, client = fake.client()
    async with http:
        score, usage = await score_article(client, "typesafe/jev-1.13", ARTICLES[0], "Src")

    # Jev scores 0-based levels; importance is 1-based like the text model's.
    assert score.importance == pytest.approx(3.9)
    assert score.importance_confidence == 0.72
    assert (score.category, score.category_confidence) == ("politics", 0.95)
    assert score.breaking == 0.26
    assert usage.cost == pytest.approx(3.99e-05)

    _, body = fake.posts[0]
    assert body["model"] == "typesafe/jev-1.13"
    assert body["state"]["outlet"] == "Vietnamese"
    assert body["questions"]["importance"]["criteria"] == IMPORTANCE_LEVELS
    assert body["questions"]["category"]["criteria"] == CATEGORIES
