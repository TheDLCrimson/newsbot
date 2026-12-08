import json
from typing import Any

import httpx
import pytest
from conftest import NOW
from fakes import FakeOpenRouter, chat_response

from newsbot.models import Article, StoredArticle
from newsbot.openrouter import OpenRouterError
from newsbot.tagging import tag_articles

ARTICLES = [
    StoredArticle(
        id=i,
        article=Article(
            url=f"https://x.example/{i}",
            url_key=f"x.example/{i}",
            source_id="src",
            region="vn",
            topic="finance",
            lang="vi",
            title=f"Tiêu đề {i}",
            blurb="",
            image_url=None,
            published_at=NOW,
        ),
    )
    for i in (1, 2, 3)
]


def tag(article_id: int, **overrides: Any) -> dict[str, Any]:
    return {
        "id": article_id,
        "category": "finance",
        "country": "VN",
        "importance": 2,
        "interest": 3,
        "summary": f"Summary {article_id}.",
        "story_key": f"story-{article_id}",
        **overrides,
    }


def requested_ids(body: dict[str, Any]) -> list[int]:
    payload = json.loads(body["messages"][1]["content"])
    return [article["id"] for article in payload["articles"]]


async def run(on_post, models=("first/m", "second/m"), known=None, interests=""):
    fake = FakeOpenRouter(on_post)
    http, client = fake.client()
    async with http:
        tags, usages = await tag_articles(
            client, list(models), ARTICLES, {"src": "Source"}, known or {}, interests
        )
    return fake, tags, usages


async def test_first_model_tags_everything() -> None:
    fake, tags, usages = await run(
        lambda path, body: chat_response({"articles": [tag(1), tag(2), tag(3)]})
    )
    assert sorted(tags) == [1, 2, 3]
    assert len(usages) == 1
    assert [body["model"] for _, body in fake.posts] == ["first/m"]


async def test_empty_answer_falls_back_to_next_model() -> None:
    # Qwen free really did this: a "successful" reply with an empty list.
    def on_post(path: str, body: dict[str, Any]) -> httpx.Response:
        if body["model"] == "first/m":
            return chat_response({"articles": []})
        return chat_response({"articles": [tag(1), tag(2), tag(3)]})

    fake, tags, usages = await run(on_post)
    assert sorted(tags) == [1, 2, 3]
    assert [body["model"] for _, body in fake.posts] == ["first/m", "second/m"]
    assert len(usages) == 1  # usage is only reported for calls with usable output


async def test_only_missing_articles_go_to_next_model() -> None:
    def on_post(path: str, body: dict[str, Any]) -> httpx.Response:
        if body["model"] == "first/m":
            return chat_response({"articles": [tag(1), tag(3, summary="  ")]})
        return chat_response({"articles": [tag(i) for i in requested_ids(body)]})

    fake, tags, usages = await run(on_post)
    assert sorted(tags) == [1, 2, 3]
    assert requested_ids(fake.posts[1][1]) == [2, 3]
    assert len(usages) == 2


async def test_a_partial_answer_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    def on_post(path: str, body: dict[str, Any]) -> httpx.Response:
        if body["model"] == "first/m":
            return chat_response({"articles": [tag(1)]})
        return chat_response({"articles": [tag(i) for i in requested_ids(body)]})

    await run(on_post)
    assert [record.getMessage() for record in caplog.records] == [
        "tagging with first/m covered 1 of 3"
    ]


async def test_upstream_error_falls_back() -> None:
    def on_post(path: str, body: dict[str, Any]) -> httpx.Response:
        if body["model"] == "first/m":
            return httpx.Response(200, json={"error": {"message": "Service overloaded"}})
        return chat_response({"articles": [tag(1), tag(2), tag(3)]})

    _, tags, _ = await run(on_post)
    assert sorted(tags) == [1, 2, 3]


async def test_all_models_failing_raises() -> None:
    with pytest.raises(OpenRouterError, match="no usable tags"):
        await run(lambda path, body: chat_response({"articles": []}))


async def test_normalizes_model_output() -> None:
    answer = {
        "articles": [
            tag(1, category="astrology", country="vn ", importance=9, story_key="Gold Price: UP!"),
            tag(2, country="Vietnam", importance=0, interest=7),
            tag(2, summary="Duplicate id is ignored."),
            tag(99),  # never requested
            {"id": 3, "category": "finance"},  # missing fields
        ]
    }
    _, tags, _ = await run(lambda path, body: chat_response(answer), models=["only/m"])

    assert sorted(tags) == [1, 2]
    assert tags[1].category == "other"
    assert tags[1].country == "VN"
    assert tags[1].importance == 5
    assert tags[1].story_key == "gold-price-up"
    assert tags[2].country == "XX"
    assert tags[2].importance == 1
    assert tags[2].interest == 5  # clamped, like importance
    assert tags[2].summary == "Summary 2."


async def test_known_stories_are_sent() -> None:
    fake, _, _ = await run(
        lambda path, body: chat_response({"articles": [tag(1), tag(2), tag(3)]}),
        known={"sjc-gold-record": "Gold hit a record."},
    )
    payload = json.loads(fake.posts[0][1]["messages"][1]["content"])
    assert payload["known_stories"] == [
        {"story_key": "sjc-gold-record", "summary": "Gold hit a record."}
    ]


async def test_reader_interests_are_sent() -> None:
    fake, _, _ = await run(
        lambda path, body: chat_response({"articles": [tag(1), tag(2), tag(3)]}),
        interests="opens games (4), skips sports (3)",
    )
    payload = json.loads(fake.posts[0][1]["messages"][1]["content"])
    assert payload["reader_interests"] == "opens games (4), skips sports (3)"
