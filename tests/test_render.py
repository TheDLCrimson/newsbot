from test_hot import SOURCES, stored

from newsbot.render import SummaryLine, escape, flag, link, story_embed, summary_messages


def test_escape_neutralizes_markdown() -> None:
    assert escape("*Big* _news_ `x` > #1 ~~no~~ |s|") == (
        r"\*Big\* \_news\_ \`x\` \> \#1 \~\~no\~\~ \|s\|"
    )


def test_link_text_cannot_break_out() -> None:
    assert link("[Hot] deal", "https://x.example/a") == "[(Hot) deal](https://x.example/a)"
    assert link("a" * 200, "u").startswith("[" + "a" * 80)


def test_flags() -> None:
    assert flag("VN") == "🇻🇳"
    assert flag("us") == "🇺🇸"
    assert flag("XX") == flag("") == flag("Vietnam") == "🌐"


def test_story_embed_links_other_outlets_once() -> None:
    lead = stored("s", "tuoitre", importance=3.5)
    articles = [
        lead,
        stored("s", "vnexpress-moinhat"),
        stored("s", "vnexpress-noibat"),  # same outlet as the line above
        stored("s", "dantri"),
    ]
    embed = story_embed(lead, articles, SOURCES, 0x123456)

    assert embed["url"] == lead.article.url
    assert embed["color"] == 0x123456
    also = embed["description"].split("Also covered by ")[1]
    assert also.count("](") == 2  # VnExpress once, Dân Trí once
    assert "tuoitre" not in also
    assert embed["timestamp"].endswith("Z")
    # Discord on Windows cannot draw a flag in a footer, so 🇸🇦 showed as "sa SA".
    assert embed["footer"]["text"].split(" · ")[1:] == ["VN", "finance"]


def test_footer_leaves_out_a_story_with_no_one_country() -> None:
    lead = stored("s", "tuoitre", country="XX")
    embed = story_embed(lead, [lead], SOURCES, 0x123456)

    assert embed["footer"]["text"].split(" · ")[1:] == ["finance"]


def test_summary_is_packed_within_discord_limits() -> None:
    lines = [
        SummaryLine(
            f"Headline number {i} " + "x" * 60, f"https://discord.com/channels/1/2/{i}", "VN", 3
        )
        for i in range(6)
    ]
    sections = [(f"Section {n}", n, lines) for n in range(12)]
    messages = summary_messages(sections)

    assert sum(len(m) for m in messages) == 12
    for embeds in messages:
        assert len(embeds) <= 10
        assert sum(len(e["title"]) + len(e["description"]) for e in embeds) <= 6000
    first = messages[0][0]["description"].splitlines()[0]
    assert first.startswith("1. [Headline number 0")
    assert first.endswith("🇻🇳 · 3 outlets")


def test_story_embed_without_image_has_no_thumbnail() -> None:
    lead = stored("s", "tuoitre")
    assert "thumbnail" not in story_embed(lead, [lead], SOURCES, 1)
