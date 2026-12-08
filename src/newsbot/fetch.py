"""Downloading and parsing RSS/Atom feeds."""

import asyncio
import logging
import ssl
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import feedparser
import httpx
import truststore
from selectolax.parser import HTMLParser

from newsbot.config import Source
from newsbot.models import Article
from newsbot.store import FeedState
from newsbot.timeutil import parse_date
from newsbot.urls import clean_url, encode_url, url_key

log = logging.getLogger(__name__)

# Still says what it is and how to reach us, but leads with the Mozilla/5.0 token.
# VnExpress's CDN answers 404 to anything that does not, but only for requests from a
# datacenter: measured on 2026-09-23, a GitHub runner in San Jose got 404 with a bare
# "newsbot/0.1" agent and 200 with this one, while a Vietnamese connection got 200 either
# way. Four VnExpress feeds, a fifth of the Vietnamese coverage, hung on this.
USER_AGENT = "Mozilla/5.0 (compatible; newsbot/0.1; +https://github.com/TheDLCrimson/newsbot)"
MAX_CONCURRENCY = 8
BLURB_MAX_CHARS = 500
# A date further ahead than this is a publisher error; fall back to the fetch time.
FUTURE_TOLERANCE = timedelta(hours=1)


@dataclass
class FetchResult:
    source: Source
    articles: list[Article] = field(default_factory=list)
    not_modified: bool = False
    error: str | None = None
    etag: str | None = None
    last_modified: str | None = None


def make_client() -> httpx.AsyncClient:
    # truststore verifies against the OS certificate store, so a TLS-intercepting
    # proxy with a locally trusted CA works without turning verification off.
    tls = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    return httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(verify=tls, retries=2),
        timeout=httpx.Timeout(20.0),
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT},
    )


async def fetch_all(
    client: httpx.AsyncClient,
    sources: list[Source],
    states: Mapping[str, FeedState],
    now: datetime,
) -> list[FetchResult]:
    limit = asyncio.Semaphore(MAX_CONCURRENCY)

    async def fetch_one(source: Source) -> FetchResult:
        async with limit:
            try:
                return await fetch_source(client, source, states.get(source.id), now)
            except Exception as exc:  # one broken feed must not stop the others
                log.exception("unexpected error while fetching %s", source.id)
                return FetchResult(source, error=f"internal error: {exc!r}")

    return await asyncio.gather(*(fetch_one(source) for source in sources))


async def fetch_source(
    client: httpx.AsyncClient, source: Source, state: FeedState | None, now: datetime
) -> FetchResult:
    headers = {}
    if state and state.etag:
        headers["If-None-Match"] = state.etag
    if state and state.last_modified:
        headers["If-Modified-Since"] = state.last_modified

    try:
        response = await client.get(source.url, headers=headers)
        if response.status_code == 304 and state:
            return FetchResult(
                source, not_modified=True, etag=state.etag, last_modified=state.last_modified
            )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        return FetchResult(source, error=f"{type(exc).__name__}: {exc}")

    feed = feedparser.parse(
        response.content,
        response_headers={"content-type": response.headers.get("content-type", "")},
    )
    if not feed.entries:
        reason = feed.get("bozo_exception") or "feed has no entries"
        return FetchResult(source, error=f"unparseable feed: {reason}")

    articles = [
        article
        for entry in feed.entries[: source.max_items]
        if (article := parse_entry(source, entry, now)) is not None
    ]
    return FetchResult(
        source,
        articles,
        etag=response.headers.get("etag"),
        last_modified=response.headers.get("last-modified"),
    )


def parse_entry(source: Source, entry: Mapping[str, Any], now: datetime) -> Article | None:
    link = (entry.get("link") or "").strip()
    title = " ".join((entry.get("title") or "").split())
    if not link.startswith(("http://", "https://")) or not title:
        return None

    published = parse_date(entry.get("published") or entry.get("updated"), source.tz)
    if published is None or published > now + FUTURE_TOLERANCE:
        published = now

    summary = entry.get("summary") or ""
    url = clean_url(link)
    return Article(
        url=url,
        url_key=url_key(url),
        source_id=source.id,
        region=source.region,
        topic=source.topic,
        lang=source.lang,
        title=title,
        blurb=_truncate(_html_to_text(summary), BLURB_MAX_CHARS),
        image_url=_image_url(entry),
        published_at=published,
    )


def _html_to_text(html: str) -> str:
    if not html.strip():
        return ""
    # The tree is kept in a local on purpose. A node borrows the parser's memory, so
    # `HTMLParser(html).body` leaves the parser unreferenced the moment the expression
    # ends and the node dangling. That crashed a run with "double free or corruption".
    tree = HTMLParser(html)
    body = tree.body
    return " ".join(body.text(separator=" ").split()) if body else ""


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return f"{cut}…"


def _image_url(entry: Mapping[str, Any]) -> str | None:
    for media in (*entry.get("media_content", ()), *entry.get("media_thumbnail", ())):
        if media.get("url") and media.get("medium", "image") == "image":
            return encode_url(media["url"])
    for enclosure in entry.get("enclosures", ()):
        if enclosure.get("type", "").startswith("image/") and enclosure.get("href"):
            return encode_url(enclosure["href"])
    # Otherwise the first inline image: VnExpress puts it in the summary,
    # The Verge and Tinhte only in the full content.
    html_bodies = [
        entry.get("summary") or "",
        *(c.get("value", "") for c in entry.get("content", ())),
    ]
    for html in filter(None, html_bodies):
        tree = HTMLParser(html)  # kept alive while the node below is read, see _html_to_text
        img = tree.css_first("img[src]")
        src = (img.attributes.get("src") or "") if img else ""
        if src.startswith(("http://", "https://")):
            return encode_url(src)
    return None
