from datetime import UTC, datetime, timedelta

import httpx
import pytest
from conftest import NOW

from newsbot.config import Source
from newsbot.fetch import fetch_source
from newsbot.pipeline import DEAD_FEED_FAILURES, ingest
from newsbot.store import Store

# Shaped like the real VnExpress feed: HTML description with a leading image.
VN_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>VN Test</title>
<item>
  <title>Giá vàng  tăng mạnh</title>
  <link>https://vn.example/gia-vang.html?utm_source=rss</link>
  <pubDate>Tue, 22 Sep 2026 21:30:00 +0700</pubDate>
  <description><![CDATA[<a href="https://vn.example/gia-vang.html">
    <img src="https://img.example/vang.jpg"></a></br>Giá vàng miếng &amp; nhẫn tăng.]]>
  </description>
</item>
<item>
  <title>Tin không có giờ</title>
  <link>https://vn.example/khong-gio.html</link>
  <pubDate>9/22/2026 9:18:00 PM</pubDate>
</item>
<item>
  <title>Tin từ tương lai</title>
  <link>https://vn.example/tuong-lai.html</link>
  <pubDate>Tue, 29 Sep 2026 09:00:00 +0700</pubDate>
</item>
<item>
  <title>Beyond max_items</title>
  <link>https://vn.example/extra.html</link>
</item>
</channel></rss>"""

OLD_FEED = """<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
<item><title>Old</title><link>https://vn.example/old.html</link>
<pubDate>Sat, 19 Sep 2026 09:00:00 +0700</pubDate></item>
<item><title>No link</title><pubDate>Tue, 22 Sep 2026 09:00:00 +0700</pubDate></item>
</channel></rss>"""


def client_for(handler: httpx.MockTransport) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=handler)


async def test_parses_vietnamese_feed(vn_source: Source) -> None:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, text=VN_FEED, headers={"etag": '"v1"'})
    )
    async with client_for(transport) as client:
        result = await fetch_source(client, vn_source, None, NOW)

    assert result.error is None
    assert result.etag == '"v1"'
    assert len(result.articles) == 3  # max_items=3

    gold, naive, future = result.articles
    assert gold.title == "Giá vàng tăng mạnh"
    assert gold.url == "https://vn.example/gia-vang.html"
    assert gold.blurb == "Giá vàng miếng & nhẫn tăng."
    assert gold.image_url == "https://img.example/vang.jpg"
    assert gold.published_at == datetime(2026, 9, 22, 14, 30, tzinfo=UTC)
    # Naive local time from a VN source is read as GMT+7.
    assert naive.published_at == datetime(2026, 9, 22, 14, 18, tzinfo=UTC)
    # Dates a week in the future are publisher errors.
    assert future.published_at == NOW


async def test_sends_conditional_headers_and_handles_304(vn_source: Source, store: Store) -> None:
    seen_headers: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers)
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(200, text=VN_FEED, headers={"etag": '"v1"'})

    async with client_for(httpx.MockTransport(handler)) as client:
        first = await ingest(store, [vn_source], NOW, client)
    async with client_for(httpx.MockTransport(handler)) as client:
        second = await ingest(store, [vn_source], NOW + timedelta(hours=1), client)

    assert first.total_new == 3
    assert second.results[0].not_modified
    assert second.total_new == 0
    assert seen_headers[1]["if-none-match"] == '"v1"'
    state = store.feed_state(vn_source.id)
    assert state is not None
    assert state.etag == '"v1"'


@pytest.mark.parametrize(
    ("response", "expected_error"),
    [
        (httpx.Response(404), "HTTPStatusError"),
        (httpx.Response(200, text="<html>not a feed</html>"), "unparseable feed"),
    ],
)
async def test_failures_are_recorded(
    vn_source: Source, store: Store, response: httpx.Response, expected_error: str
) -> None:
    async with client_for(httpx.MockTransport(lambda request: response)) as client:
        report = await ingest(store, [vn_source], NOW, client)

    assert report.failed[0].error is not None
    assert expected_error in report.failed[0].error
    state = store.feed_state(vn_source.id)
    assert state is not None
    assert state.consecutive_failures == 1


async def test_network_error_does_not_stop_other_feeds(vn_source: Source, store: Store) -> None:
    other = vn_source.model_copy(update={"id": "other", "url": "https://other.example/rss"})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "other.example":
            raise httpx.ConnectError("connection refused")
        return httpx.Response(200, text=VN_FEED)

    async with client_for(httpx.MockTransport(handler)) as client:
        report = await ingest(store, [vn_source, other], NOW, client)

    assert report.total_new == 3
    assert [r.source.id for r in report.failed] == ["other"]


async def test_shared_article_is_credited_to_editor_pick_feed(
    vn_source: Source, store: Store
) -> None:
    picks = vn_source.model_copy(
        update={"id": "picks", "url": "https://picks.example/rss", "editor_pick": True}
    )
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=VN_FEED))
    async with client_for(transport) as client:
        # The generic feed is listed first, yet the curated one must win.
        report = await ingest(store, [vn_source, picks], NOW, client)

    assert report.new_by_source == {"picks": 3, "vn-test": 0}


async def test_image_from_full_content(vn_source: Source) -> None:
    # The Verge only has its image inside <content:encoded>.
    feed = """<?xml version="1.0"?>
    <rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel>
    <item><title>Rivian R2</title><link>https://verge.example/r2</link>
    <description>Plain text summary.</description>
    <content:encoded><![CDATA[<figure><img src="https://img.example/r2.jpg"/></figure>]]>
    </content:encoded></item></channel></rss>"""
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=feed))
    async with client_for(transport) as client:
        result = await fetch_source(client, vn_source, None, NOW)

    assert result.articles[0].image_url == "https://img.example/r2.jpg"
    assert result.articles[0].blurb == "Plain text summary."


async def test_skips_stale_and_linkless_items(vn_source: Source, store: Store) -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=OLD_FEED))
    async with client_for(transport) as client:
        report = await ingest(store, [vn_source], NOW, client)

    assert report.total_new == 0
    assert report.skipped_old == 1
    assert store.count_articles() == 0


async def test_a_feed_that_keeps_failing_is_reported_dead(vn_source: Source, store: Store) -> None:
    # Nothing else watches feed health between briefings, so a dead feed has to make the
    # run go red rather than rot quietly for weeks.
    down = httpx.MockTransport(lambda request: httpx.Response(500))
    async with client_for(down) as client:
        for run in range(1, DEAD_FEED_FAILURES):
            report = await ingest(store, [vn_source], NOW + timedelta(hours=run), client)
            assert report.dead == {}

        report = await ingest(store, [vn_source], NOW + timedelta(hours=99), client)

    assert report.dead == {vn_source.id: DEAD_FEED_FAILURES}
    assert not report.healthy


async def test_one_good_fetch_clears_the_dead_flag(vn_source: Source, store: Store) -> None:
    down = httpx.MockTransport(lambda request: httpx.Response(500))
    async with client_for(down) as client:
        for run in range(DEAD_FEED_FAILURES):
            await ingest(store, [vn_source], NOW + timedelta(hours=run), client)

    up = httpx.MockTransport(lambda request: httpx.Response(200, text=VN_FEED))
    async with client_for(up) as client:
        report = await ingest(store, [vn_source], NOW, client)

    assert report.dead == {}
    assert report.healthy


async def test_a_healthy_run_is_green(vn_source: Source, store: Store) -> None:
    up = httpx.MockTransport(lambda request: httpx.Response(200, text=VN_FEED))
    async with client_for(up) as client:
        report = await ingest(store, [vn_source], NOW, client)

    assert report.healthy
