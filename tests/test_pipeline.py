import json
from datetime import timedelta
from typing import Any

import httpx
from conftest import NOW
from fakes import CHEAP_ENDPOINT, FakeOpenRouter, chat_response
from test_scoring import JEV_ANSWER

from newsbot import pipeline
from newsbot.models import Article
from newsbot.pipeline import enrich
from newsbot.store import Store


def add_articles(store: Store, count: int, source_id: str = "tuoitre") -> list[int]:
    store.add_new(
        [
            Article(
                url=f"https://x.example/{source_id}/{i}",
                url_key=f"x.example/{source_id}/{i}",
                source_id=source_id,
                region="vn",
                topic="general",
                lang="vi",
                title=f"Bài {i}",
                blurb="",
                image_url=None,
                published_at=NOW - timedelta(minutes=count - i),
            )
            for i in range(count)
        ],
        NOW,
    )
    return [s.id for s in store.recent_articles(NOW - timedelta(days=1))]


def tag_everything(body: dict[str, Any]) -> httpx.Response:
    payload = json.loads(body["messages"][1]["content"])
    return chat_response(
        {
            "articles": [
                {
                    "id": article["id"],
                    "category": "finance",
                    "country": "VN",
                    "importance": 2,
                    "interest": 4,
                    "summary": f"Summary {article['id']}.",
                    "story_key": f"story-{article['id']}",
                }
                for article in payload["articles"]
            ]
        }
    )


async def run_enrich(store: Store, on_post) -> tuple[FakeOpenRouter, pipeline.EnrichReport]:
    fake = FakeOpenRouter(on_post)
    http, client = fake.client()
    async with http:
        report = await enrich(store, client, ["text/m"], "typesafe/jev-1.13", {}, NOW)
    return fake, report


async def test_enrich_tags_and_scores_everything_in_batches(store: Store, monkeypatch) -> None:
    monkeypatch.setattr(pipeline, "TAG_BATCH_SIZE", 2)
    add_articles(store, 5)

    def on_post(path: str, body: dict[str, Any]) -> httpx.Response:
        if path.endswith("/decisions"):
            return httpx.Response(200, json=JEV_ANSWER)
        return tag_everything(body)

    fake, report = await run_enrich(store, on_post)

    assert (report.tagged, report.scored, report.tag_failed, report.score_failed) == (5, 5, 0, 0)
    assert store.untagged(NOW - timedelta(days=1), 3, 100) == []
    chat_bodies = [body for path, body in fake.posts if path.endswith("/completions")]
    assert len(chat_bodies) == 3
    # Later batches see the stories created by earlier ones.
    known = [json.loads(b["messages"][1]["content"])["known_stories"] for b in chat_bodies]
    assert [len(k) for k in known] == [0, 2, 4]


async def test_failures_are_counted_and_retried_next_run(store: Store) -> None:
    add_articles(store, 2)

    def failing(path: str, body: dict[str, Any]) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": "nope"}})

    _, report = await run_enrich(store, failing)
    assert (report.tag_failed, report.score_failed) == (2, 2)

    _, report = await run_enrich(
        store,
        lambda path, body: (
            httpx.Response(200, json=JEV_ANSWER)
            if path.endswith("/decisions")
            else tag_everything(body)
        ),
    )
    assert (report.tagged, report.scored) == (2, 2)


FP4_ONLY = [{**CHEAP_ENDPOINT, "quantization": "fp4"}]


async def test_a_backup_model_the_guard_refuses_only_fails_its_articles(store: Store) -> None:
    # Production, 2026-12-07: DeepSeek tagged 24 of 25 and the free backup had no
    # full-precision provider left, so the refusal crashed the run and lost all 24 tags.
    add_articles(store, 3)

    def on_post(path: str, body: dict[str, Any]) -> httpx.Response:
        if path.endswith("/decisions"):
            return httpx.Response(200, json=JEV_ANSWER)
        response = tag_everything(body)
        answer = json.loads(response.json()["choices"][0]["message"]["content"])
        return chat_response({"articles": answer["articles"][:-1]})

    fake = FakeOpenRouter(
        on_post,
        endpoints={
            "text/m": [CHEAP_ENDPOINT],
            "backup/m": FP4_ONLY,
            "typesafe/jev-1.13": [CHEAP_ENDPOINT],
        },
    )
    http, client = fake.client()
    async with http:
        report = await enrich(store, client, ["text/m", "backup/m"], "typesafe/jev-1.13", {}, NOW)

    assert (report.tagged, report.tag_failed, report.scored) == (2, 1, 3)
    assert len(store.untagged(NOW - timedelta(days=1), 3, 100)) == 1


async def test_a_scoring_model_the_guard_refuses_fails_its_articles(store: Store) -> None:
    add_articles(store, 2)
    fake = FakeOpenRouter(
        lambda path, body: tag_everything(body),
        endpoints={"text/m": [CHEAP_ENDPOINT], "typesafe/jev-1.13": FP4_ONLY},
    )
    http, client = fake.client()
    async with http:
        report = await enrich(store, client, ["text/m"], "typesafe/jev-1.13", {}, NOW)

    assert (report.tagged, report.scored, report.score_failed) == (2, 0, 2)


async def test_enrichment_is_capped_per_run(store: Store, monkeypatch) -> None:
    # A cold start has hundreds of articles waiting. Tagging batches run one after another,
    # so without a cap the job is killed on its wall-clock limit and loses everything.
    monkeypatch.setattr(pipeline, "ENRICH_LIMIT", 30)
    add_articles(store, 80)
    _fake, report = await run_enrich(
        store,
        lambda path, body: (
            httpx.Response(200, json=JEV_ANSWER)
            if path.endswith("/decisions")
            else tag_everything(body)
        ),
    )

    assert (report.tagged, report.scored) == (30, 30)
    assert len(store.untagged(NOW - timedelta(days=1), 3, 500)) == 50
