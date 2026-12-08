import json
from datetime import timedelta
from typing import Any

import httpx
from conftest import NOW
from fakes import FakeOpenRouter, chat_response
from test_hot import SOURCES
from test_pipeline import add_articles

from newsbot.merge import merge_duplicate_stories
from newsbot.models import Score, Tag
from newsbot.store import BreakingDecision, Store

SOURCE_LIST = list(SOURCES.values())
EARLIER = NOW - timedelta(hours=1)


def story(
    store: Store,
    key: str,
    outlets: tuple[str, ...],
    importance: float = 3.0,
    tagged_at=EARLIER,
) -> None:
    for source_id in outlets:
        [article_id] = add_articles(store, 1, source_id)[-1:]
        store.save_tags({article_id: Tag("finance", "VN", 3, f"{key}.", key, "m")}, tagged_at)
        store.save_score(article_id, Score(importance, 0.8, "finance", 0.9, 0.4), tagged_at)


def keys_by_source(store: Store) -> dict[str, str]:
    return {
        a.article.source_id: a.tag.story_key
        for a in store.tagged_articles(NOW - timedelta(days=1))
        if a.tag
    }


def matches(*pairs: tuple[str, str]) -> list[dict[str, str]]:
    return [{"new_key": new, "existing_key": old} for new, old in pairs]


async def run(store: Store, found: Any, same_event: float = 0.9) -> tuple[FakeOpenRouter, Any]:
    def on_post(path: str, body: dict[str, Any]) -> httpx.Response:
        if path.endswith("/decisions"):
            answer = {"same_event": {"type": "noul", "noul": same_event}}
            return httpx.Response(200, json={"answers": answer, "usage": {"cost": 1e-5}})
        return chat_response({"matches": found})

    fake = FakeOpenRouter(on_post)
    http, client = fake.client()
    async with http:
        report = await merge_duplicate_stories(
            store, client, ["m/1"], "typesafe/jev-1.13", SOURCE_LIST, NOW, NOW
        )
    return fake, report


async def test_folds_a_new_duplicate_into_the_bigger_story(store: Store) -> None:
    story(store, "ftse-upgrade", ("tuoitre", "dantri"))
    story(store, "unrelated", ("vnexpress-moinhat",))
    story(store, "vietnam-ftse-rank", ("cafef",), tagged_at=NOW)

    fake, report = await run(store, matches(("vietnam-ftse-rank", "ftse-upgrade")))

    assert (report.new_stories, report.proposed, report.merged_keys) == (1, 1, 1)
    assert keys_by_source(store) == {
        "tuoitre": "ftse-upgrade",
        "dantri": "ftse-upgrade",
        "cafef": "ftse-upgrade",
        "vnexpress-moinhat": "unrelated",
    }
    payload = json.loads(fake.posts[0][1]["messages"][1]["content"])
    assert [s["story_key"] for s in payload["new_stories"]] == ["vietnam-ftse-rank"]
    assert {s["story_key"] for s in payload["existing_stories"]} == {
        "ftse-upgrade",
        "unrelated",
        "vietnam-ftse-rank",
    }
    # Jev was asked to confirm the proposed pair.
    [verify] = [b for p, b in fake.posts if p.endswith("/decisions")]
    assert verify["state"]["story_a"]["summary"] == "vietnam-ftse-rank."
    assert verify["state"]["story_b"]["summary"] == "ftse-upgrade."


async def test_jev_vetoes_same_topic_matches_and_they_are_not_rechecked(store: Store) -> None:
    # On 2026-09-23 the text model matched a UN General Assembly preview with a speech there.
    story(store, "guterres-gaza-speech", ("tuoitre", "dantri"))
    story(store, "unga-preview", ("cafef",), tagged_at=NOW)

    _, report = await run(store, matches(("unga-preview", "guterres-gaza-speech")), 0.11)
    assert (report.proposed, report.merged_keys) == (1, 0)
    assert keys_by_source(store)["cafef"] == "unga-preview"

    fake, report = await run(store, matches(("unga-preview", "guterres-gaza-speech")), 0.99)
    assert (report.known_different, report.merged_keys) == (1, 0)
    assert not [p for p, _ in fake.posts if p.endswith("/decisions")]


async def test_announced_key_survives_so_it_is_not_announced_twice(store: Store) -> None:
    story(store, "posted", ("cafef",))
    story(store, "big", ("tuoitre", "dantri"), tagged_at=NOW)
    store.record_breaking(BreakingDecision("posted", "live", NOW, "r", 1, 4.6, 1, "msg-1"))

    await run(store, matches(("big", "posted")))

    assert set(keys_by_source(store).values()) == {"posted"}
    [decision] = store.breaking_decisions("live", NOW - timedelta(hours=1))
    assert decision.message_id == "msg-1"


async def test_chained_matches_follow_earlier_merges(store: Store) -> None:
    story(store, "a", ("tuoitre", "dantri"))
    story(store, "b", ("cafef",), tagged_at=NOW)
    story(store, "c", ("vnexpress-moinhat",), tagged_at=NOW)

    _, report = await run(store, matches(("b", "a"), ("c", "b")))

    assert report.merged_keys == 2
    assert set(keys_by_source(store).values()) == {"a"}


async def test_rejects_bogus_matches(store: Store) -> None:
    story(store, "old", ("tuoitre",))
    story(store, "new", ("dantri",), tagged_at=NOW)

    bogus = [
        *matches(("old", "new")),  # "old" is not a new story
        *matches(("new", "ghost")),  # unknown key
        *matches(("new", "new")),  # self match
        "junk",
    ]
    _, report = await run(store, bogus)
    assert (report.proposed, report.merged_keys) == (0, 0)


async def test_no_model_call_without_new_important_stories(store: Store) -> None:
    story(store, "major", ("tuoitre",))
    story(store, "minor-new", ("dantri",), importance=1.5, tagged_at=NOW)

    def fail(path: str, body: dict[str, Any]) -> httpx.Response:
        raise AssertionError("nothing new worth matching")

    fake = FakeOpenRouter(fail)
    http, client = fake.client()
    async with http:
        report = await merge_duplicate_stories(
            store, client, ["m/1"], "typesafe/jev-1.13", SOURCE_LIST, NOW, NOW
        )
    assert (report.new_stories, report.merged_keys) == (0, 0)
