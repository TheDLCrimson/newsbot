"""Turning stories into Discord messages."""

import re
from dataclasses import dataclass
from typing import Any

from newsbot.config import Source
from newsbot.discord_api import (
    EMBED_DESCRIPTION_CHARS,
    EMBED_TITLE_CHARS,
    EMBED_TOTAL_CHARS,
    EMBEDS_PER_MESSAGE,
)
from newsbot.models import StoredArticle
from newsbot.timeutil import to_db
from newsbot.urls import encode_url, is_usable

_MARKDOWN = re.compile(r"([\\*_~`|>#])")
LINK_TEXT_CHARS = 90


def escape(text: str) -> str:
    """Neutralize Discord markdown in untrusted text such as headlines."""
    return _MARKDOWN.sub(r"\\\1", text)


def link(text: str, url: str) -> str:
    """A masked link whose text cannot break out of the brackets."""
    label = escape(truncate(text, LINK_TEXT_CHARS)).replace("[", "(").replace("]", ")")
    return f"[{label}]({url})"


def truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def flag(country: str) -> str:
    """🇻🇳 for VN; 🌐 for XX or anything that is not a two-letter code."""
    if len(country) != 2 or not country.isalpha() or country.upper() == "XX":
        return "🌐"
    return "".join(chr(0x1F1E6 + ord(letter) - ord("A")) for letter in country.upper())


def story_embed(
    lead: StoredArticle,
    articles: list[StoredArticle],
    sources: dict[str, Source],
    color: int,
) -> dict[str, Any]:
    """One story: the lead article, its English summary, and links to other outlets."""
    source = sources.get(lead.article.source_id)
    lead_outlet = source.outlet_id if source else lead.article.source_id
    others: dict[str, StoredArticle] = {}
    for stored in articles:
        other = sources.get(stored.article.source_id)
        outlet = other.outlet_id if other else stored.article.source_id
        if outlet != lead_outlet:
            others.setdefault(outlet, stored)

    description = escape(lead.tag.summary) if lead.tag else escape(lead.article.blurb)
    if others:
        also = " · ".join(
            link(_source_name(stored, sources), stored.article.url) for stored in others.values()
        )
        description += f"\n\n📰 Also covered by {also}"

    country = lead.tag.country if lead.tag else "XX"
    category = lead.tag.category if lead.tag else ""
    # No flag here: Discord on Windows draws a flag in a footer as its two letters.
    footer = [_source_name(lead, sources), country if flag(country) != "🌐" else "", category]
    embed: dict[str, Any] = {
        "title": truncate(lead.article.title, EMBED_TITLE_CHARS),
        "url": lead.article.url,
        "description": truncate(description, EMBED_DESCRIPTION_CHARS),
        "color": color,
        "footer": {"text": " · ".join(part for part in footer if part)},
        "timestamp": to_db(lead.article.published_at),
    }
    # Discord rejects the whole message over one malformed image URL, so check them here
    # too: rows stored before fetch.py started escaping them can still hold a raw space.
    candidates = [lead.article.image_url, *(s.article.image_url for s in articles)]
    image = next((encode_url(url) for url in candidates if url and is_usable(url)), None)
    if image:
        embed["thumbnail"] = {"url": image}
    return embed


@dataclass(frozen=True)
class SummaryLine:
    title: str
    jump_url: str
    country: str
    outlets: int


def summary_messages(
    sections: list[tuple[str, int, list[SummaryLine]]],
) -> list[list[dict[str, Any]]]:
    """Table-of-contents embeds, one per section, packed into as few messages as fit."""
    embeds = []
    for title, color, lines in sections:
        rows = []
        for number, line in enumerate(lines, start=1):
            extra = f" · {line.outlets} outlets" if line.outlets > 1 else ""
            rows.append(f"{number}. {link(line.title, line.jump_url)} {flag(line.country)}{extra}")
        embeds.append(
            {
                "title": title,
                "color": color,
                "description": _fit_lines(rows, EMBED_DESCRIPTION_CHARS),
            }
        )

    messages: list[list[dict[str, Any]]] = [[]]
    size = 0
    for embed in embeds:
        embed_size = len(embed["title"]) + len(embed["description"])
        if len(messages[-1]) == EMBEDS_PER_MESSAGE or size + embed_size > EMBED_TOTAL_CHARS:
            messages.append([])
            size = 0
        messages[-1].append(embed)
        size += embed_size
    return [message for message in messages if message]


def _fit_lines(rows: list[str], limit: int) -> str:
    """Join whole lines only; a cut link would render as broken markdown."""
    kept: list[str] = []
    for row in rows:
        if len("\n".join([*kept, row])) > limit:
            break
        kept.append(row)
    return "\n".join(kept)


def _source_name(stored: StoredArticle, sources: dict[str, Source]) -> str:
    source = sources.get(stored.article.source_id)
    return source.name if source else stored.article.source_id
