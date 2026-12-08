"""Command line entry point.

news run       the hourly job: fetch, tag and score, then post or record #breaking
news briefing  post today's daily briefing to the forum channel (--preview to only print it,
               --if-due to skip it before 06:50 GMT+7)
news hot       how the #breaking rules judge the last N hours, for tuning thresholds
news taste     what the reader's Discord reactions say they want more and less of
news fetch     fetch only
news status    feed health
news compare   compare the configured models on real stored articles
"""

import argparse
import asyncio
import logging
import sys
from datetime import timedelta
from pathlib import Path

import httpx

from newsbot import breaking, feedback
from newsbot.briefing import (
    DUE_AT,
    SECTIONS_BY_KEY,
    compose,
    hotness,
    is_due,
    post_briefing,
    rebrief_cutoff,
)
from newsbot.config import Settings, Source, load_sources
from newsbot.discord_api import Bot
from newsbot.evaluate import compare, render_report
from newsbot.feedback import Taste
from newsbot.fetch import make_client
from newsbot.hot import Candidate, breaking_reason, build_stories
from newsbot.merge import merge_duplicate_stories
from newsbot.openrouter import OpenRouter
from newsbot.pipeline import EnrichReport, IngestReport, enrich, ingest
from newsbot.store import Store
from newsbot.timeutil import VN_TZ, utcnow, vn_day


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="news", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    run_cmd = commands.add_parser("run", help="fetch, enrich, then post or record #breaking")
    run_cmd.add_argument(
        "--mode", choices=["dry-run", "live"], help="override NEWS_BREAKING_MODE for this run"
    )
    briefing_cmd = commands.add_parser("briefing", help="post today's daily briefing")
    briefing_cmd.add_argument("--preview", action="store_true", help="print it, post nothing")
    briefing_cmd.add_argument(
        "--if-due", action="store_true", help=f"do nothing before {DUE_AT:%H:%M} GMT+7"
    )
    hot_cmd = commands.add_parser("hot", help="show how the #breaking rules judge recent stories")
    hot_cmd.add_argument("--hours", type=float, default=24, help="look-back window")
    hot_cmd.add_argument("--top", type=int, default=30, help="stories to list")
    commands.add_parser("taste", help="what the reader's reactions say they want")
    commands.add_parser("fetch", help="fetch all sources and store new articles")
    commands.add_parser("status", help="show feed health and recent article counts")
    compare_cmd = commands.add_parser(
        "compare", help="compare the configured models on real stored articles"
    )
    compare_cmd.add_argument("--n", type=int, default=20, help="number of articles")
    compare_cmd.add_argument("--seed", type=int, default=7, help="sampling seed")
    compare_cmd.add_argument("--out", type=Path, default=Path("data/model-comparison.md"))
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # Windows consoles default to a legacy code page; Vietnamese text needs UTF-8.
    sys.stdout.reconfigure(encoding="utf-8")

    settings = Settings()
    if args.command == "run" and args.mode:
        settings = settings.model_copy(update={"breaking_mode": args.mode})
    sources = load_sources(settings.sources_path)
    if args.command in {"run", "compare"} and settings.openrouter_api_key is None:
        parser.error("set NEWS_OPENROUTER_API_KEY in .env first")
    live = args.command == "run" and settings.breaking_mode == "live"
    posting = args.command == "briefing" and not args.preview
    if (live or posting) and settings.discord_bot_token is None:
        parser.error("talking to Discord needs NEWS_DISCORD_BOT_TOKEN")
    if live and settings.discord_breaking_channel is None:
        parser.error("live mode needs NEWS_DISCORD_BREAKING_CHANNEL")
    if posting and settings.discord_briefing_channel is None:
        parser.error("set NEWS_DISCORD_BRIEFING_CHANNEL first")

    with Store(settings.db_path) as store:
        match args.command:
            case "run":
                return asyncio.run(_run(store, sources, settings))
            case "briefing":
                if args.preview:
                    _print_briefing_preview(store, sources)
                elif args.if_due and not is_due(utcnow()):
                    print(f"briefing not due before {DUE_AT:%H:%M} GMT+7")
                else:
                    print(asyncio.run(_briefing(store, sources, settings)))
            case "hot":
                _print_hot(store, sources, settings, args.hours, args.top)
            case "taste":
                _print_taste(store, settings)
            case "fetch":
                report = asyncio.run(_fetch(store, sources))
                _print_ingest(report)
                return 0 if report.healthy else 1
            case "compare":
                report_md = asyncio.run(_compare(store, sources, settings, args.n, args.seed))
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(report_md, encoding="utf-8")
                print(f"Wrote {args.out}")
            case "status":
                _print_status(store, [source.id for source in sources])
    return 0


async def _run(store: Store, sources: list[Source], settings: Settings) -> int:
    assert settings.openrouter_api_key is not None
    now = utcnow()
    async with make_client() as http:
        ingest_report = await ingest(store, sources, now, http)
        client = OpenRouter(http, settings.openrouter_api_key.get_secret_value())
        # Read the reactions back before tagging, so today's articles are judged against
        # the freshest picture of what the reader opens.
        bot = _bot(http, settings)
        if bot is not None and settings.discord_briefing_channel is not None:
            await feedback.collect(store, bot, settings.reactions, now, settings.discord_reader_id)
        profile = feedback.taste(store, settings.reactions, now)
        enrich_report = await enrich(
            store,
            client,
            settings.text_models,
            settings.scoring_model,
            {source.id: source.name for source in sources},
            now,
            feedback.profile_text(profile),
        )
        # Tags saved by this run carry tagged_at == now.
        merge_report = await merge_duplicate_stories(
            store, client, settings.text_models, settings.scoring_model, sources, now, now
        )
        mode = settings.breaking_mode
        found = breaking.candidates(store, sources, settings.breaking, now, mode)
        edits = 0
        if mode == "live":
            assert bot is not None and settings.discord_breaking_channel is not None
            channel = settings.discord_breaking_channel
            found = await breaking.announce(store, bot, channel, sources, found, now)
            edits = await breaking.refresh(store, bot, channel, sources, now)
        else:
            breaking.record_dry_run(store, found, now)

    _print_ingest(ingest_report, verbose=False)
    _print_enrich(enrich_report)
    _print_profile(profile, bot is not None)
    print(
        f"Merge: {merge_report.merged_keys} of {merge_report.proposed} proposed duplicates "
        f"confirmed ({merge_report.known_different} already known to differ) for "
        f"{merge_report.new_stories} new stories, cost ${merge_report.cost:.5f}."
    )
    _print_breaking(found, {source.id: source for source in sources}, mode, edits)
    # A red run is the alert: nothing else watches feed health between briefings.
    return 0 if ingest_report.healthy else 1


async def _briefing(store: Store, sources: list[Source], settings: Settings) -> str:
    assert settings.discord_briefing_channel is not None
    async with make_client() as http:
        bot = _bot(http, settings)
        assert bot is not None
        return await post_briefing(
            store,
            bot,
            settings.discord_briefing_channel,
            sources,
            utcnow(),
            settings.reactions,
        )


def _print_briefing_preview(store: Store, sources: list[Source]) -> None:
    now = utcnow()
    by_id = {source.id: source for source in sources}
    stories = build_stories(store.tagged_articles(now - timedelta(hours=24)), by_id)
    by_key = {story.key: story for story in stories}
    section = None
    # Same exclusion the real run applies, so the preview matches what would be posted.
    briefed = store.briefed_story_keys(rebrief_cutoff(now))
    for item in compose(stories, briefed):
        story = by_key[item.story_key]
        if item.section != section:
            section = item.section
            print(f"\n{SECTIONS_BY_KEY[section].title}")
        tag = story.lead.tag
        print(
            f"  {hotness(story):4.1f} {len(story.outlets)} outlets  "
            f"[{tag.country if tag else '??'}] {story.lead.article.title[:90]}"
        )


async def _fetch(store: Store, sources: list[Source]) -> IngestReport:
    async with make_client() as client:
        return await ingest(store, sources, utcnow(), client)


async def _compare(
    store: Store, sources: list[Source], settings: Settings, n: int, seed: int
) -> str:
    assert settings.openrouter_api_key is not None
    async with make_client() as http:
        client = OpenRouter(http, settings.openrouter_api_key.get_secret_value())
        result = await compare(
            store, sources, client, settings.text_models, settings.scoring_model, utcnow(), n, seed
        )
    return render_report(result)


def _bot(http: httpx.AsyncClient, settings: Settings) -> Bot | None:
    """Everything that talks to Discord, or None when no token is configured."""
    if settings.discord_bot_token is None:
        return None
    return Bot(http, settings.discord_bot_token.get_secret_value())


def _print_profile(profile: Taste | None, bot: bool) -> None:
    if profile is None:
        why = "not enough reactions yet" if bot else "no NEWS_DISCORD_BOT_TOKEN"
        print(f"Reader: no profile ({why}); ranking is impersonal.")
        return
    print(f"Reader: {profile.signals} signals, {feedback.profile_text(profile)[:160]}")


def _print_taste(store: Store, settings: Settings) -> None:
    now = utcnow()
    rules = settings.reactions
    profile = feedback.taste(store, rules, now)
    rows = store.reactions(vn_day(now - timedelta(days=rules.profile_days)))
    if profile is None:
        print(
            f"No profile yet: {sum(1 for r in rows if r.signal)} clear signals in the last "
            f"{rules.profile_days} days, {rules.min_signals} needed.\n"
        )
    else:
        print(f"From {profile.signals} reactions in the last {rules.profile_days} days:")
        print(f"  opens  {_topics(profile.liked) or '-'}")
        print(f"  skips  {_topics(profile.skipped) or '-'}\n")
        print("Sent to the tagging model as:")
        print(f"  {feedback.profile_text(profile)}\n")
    print(f"{'day':11} {'pos':>3} {'neg':>3}  category    story")
    for row in rows:
        mark = {1: "+", -1: "-"}.get(row.signal, " ")
        print(
            f"{row.day:11} {row.positive:>3} {row.negative:>3} {mark} "
            f"{row.category:11} {row.title[:70]}"
        )


def _topics(counts: list[tuple[str, int]]) -> str:
    return ", ".join(f"{name} x{times}" for name, times in counts)


def _print_ingest(report: IngestReport, verbose: bool = True) -> None:
    for result in sorted(report.results, key=lambda r: r.source.id):
        if result.error:
            status = f"FAILED  {result.error}"
        elif result.not_modified:
            status = "not modified"
        else:
            status = f"{report.new_by_source[result.source.id]:3} new / {len(result.articles)} read"
        if verbose or result.error:
            print(f"  {result.source.id:24} {status}")
    print(
        f"Fetch: {report.total_new} new articles, {len(report.failed)} failed feeds, "
        f"{report.skipped_old} too old to ingest, pruned {report.pruned_articles} articles "
        f"and {report.pruned_seen} seen URLs."
    )
    for source_id, failures in sorted(report.dead.items()):
        print(f"DEAD FEED: {source_id} has failed {failures} runs in a row. Check or disable it.")


def _print_enrich(report: EnrichReport) -> None:
    print(
        f"Models: tagged {report.tagged} (failed {report.tag_failed}), "
        f"scored {report.scored} (failed {report.score_failed}), cost ${report.cost:.5f}."
    )


def _print_breaking(
    candidates: list[Candidate], sources: dict[str, Source], mode: str, edits: int
) -> None:
    updated = f", updated {edits} earlier posts" if edits else ""
    if not candidates:
        print(f"#breaking ({mode}): nothing new{updated}.")
        return
    print(f"#breaking ({mode}): {len(candidates)} stories{updated}")
    for candidate in candidates:
        story = candidate.story
        lead = story.lead
        source = sources.get(lead.article.source_id)
        print(f"  [{candidate.reason}] {lead.article.title}")
        print(f"      {source.name if source else lead.article.source_id} · {lead.article.url}")


def _print_hot(
    store: Store, sources: list[Source], settings: Settings, hours: float, top: int
) -> None:
    """Judge every story of the last `hours` as if they were all inside the rules' window."""
    now = utcnow()
    by_id = {source.id: source for source in sources}
    articles = store.tagged_articles(now - timedelta(hours=hours))
    stories = build_stories(articles, by_id)
    judged = [(story, breaking_reason(story, settings.breaking)) for story in stories]
    judged.sort(key=lambda j: (j[1] is not None, j[0].importance, len(j[0].outlets)), reverse=True)

    firing = sum(1 for _, reason in judged if reason)
    print(
        f"{len(articles)} tagged articles, {len(stories)} stories in the last {hours:g}h; "
        f"{firing} would qualify for #breaking.\n"
    )
    print(f"{'rule':30} {'outl':>4} {'imp':>4} {'conf':>5} {'brk':>5}  story / lead article")
    for story, reason in judged[:top]:
        conf = f"{story.confidence:.2f}" if story.confidence is not None else "-"
        brk = f"{story.breaking_probability:.2f}" if story.breaking_probability is not None else "-"
        print(
            f"{reason or '':30} {len(story.outlets):>4} {story.importance:>4.1f} {conf:>5} "
            f"{brk:>5}  {story.key}"
        )
        print(f"{'':57}{story.lead.article.title[:90]}")

    mode = settings.breaking_mode
    decisions = store.breaking_decisions(mode, now - timedelta(hours=hours))
    print(f"\nRecorded #breaking decisions ({mode}), last {hours:g}h: {len(decisions)}")
    for decision in decisions:
        at = decision.decided_at.astimezone(VN_TZ).strftime("%d/%m %H:%M")
        print(f"  {at}  [{decision.reason}] {decision.story_key}")


def _print_status(store: Store, source_ids: list[str]) -> None:
    now = utcnow()
    counts = store.count_by_source(now - timedelta(hours=24))
    states = {state.source_id: state for state in store.feed_states()}
    print(f"{'source':24} {'24h':>4}  last success (GMT+7)  failures")
    for source_id in source_ids:
        state = states.get(source_id)
        last = (
            state.last_success_at.astimezone(VN_TZ).strftime("%d/%m %H:%M")
            if state and state.last_success_at
            else "never"
        )
        failures = state.consecutive_failures if state else 0
        print(f"{source_id:24} {counts.get(source_id, 0):>4}  {last:20}  {failures}")
    print(f"\n{store.count_articles()} articles stored.")
