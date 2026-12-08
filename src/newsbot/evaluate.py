"""Side-by-side model comparison on real stored articles, written as a Markdown report."""

import asyncio
import random
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from newsbot.config import Source
from newsbot.models import Score, StoredArticle, Tag
from newsbot.openrouter import OpenRouter, Usage
from newsbot.scoring import score_article
from newsbot.store import Store
from newsbot.tagging import tag_articles
from newsbot.timeutil import VN_TZ

# Rough production volume, used to turn sample cost into a monthly estimate.
ARTICLES_PER_MONTH = 800 * 30
JEV_CONCURRENCY = 8


@dataclass
class ModelRun:
    model: str
    seconds: float = 0.0
    usage: list[Usage] = field(default_factory=list)
    error: str | None = None

    @property
    def cost(self) -> float:
        return sum(u.cost for u in self.usage)

    @property
    def tokens(self) -> tuple[int, int]:
        return sum(u.input_tokens for u in self.usage), sum(u.output_tokens for u in self.usage)


@dataclass
class Comparison:
    created_at: datetime
    sample: list[StoredArticle]
    source_names: dict[str, str]
    text_runs: list[ModelRun]
    tags: dict[str, dict[int, Tag]]
    scoring_run: ModelRun
    scores: dict[int, Score]


def pick_sample(articles: list[StoredArticle], n: int, seed: int) -> list[StoredArticle]:
    """Spread the sample across (region, topic) groups, preferring articles with a blurb."""
    rng = random.Random(seed)
    groups: dict[tuple[str, str], list[StoredArticle]] = defaultdict(list)
    for stored in articles:
        groups[(stored.article.region, stored.article.topic)].append(stored)
    for members in groups.values():
        rng.shuffle(members)
        members.sort(key=lambda s: not s.article.blurb)
    sample: list[StoredArticle] = []
    queues = [groups[key] for key in sorted(groups)]
    while len(sample) < n and any(queues):
        for queue in queues:
            if queue and len(sample) < n:
                sample.append(queue.pop(0))
    return sample


async def compare(
    store: Store,
    sources: list[Source],
    client: OpenRouter,
    text_models: list[str],
    scoring_model: str,
    now: datetime,
    n: int = 20,
    seed: int = 7,
) -> Comparison:
    sample = pick_sample(store.recent_articles(now - timedelta(hours=48)), n, seed)
    names = {source.id: source.name for source in sources}

    async def run_text(model: str) -> tuple[ModelRun, dict[int, Tag]]:
        run = ModelRun(model)
        started = time.perf_counter()
        tags: dict[int, Tag] = {}
        try:
            # One model per run, no fallback, so each is judged on its own output.
            tags, usages = await tag_articles(client, [model], sample, names, {})
            run.usage.extend(usages)
        except Exception as exc:
            run.error = f"{type(exc).__name__}: {exc}"
        run.seconds = time.perf_counter() - started
        return run, tags

    async def run_scoring() -> tuple[ModelRun, dict[int, Score]]:
        run = ModelRun(scoring_model)
        limit = asyncio.Semaphore(JEV_CONCURRENCY)
        scores: dict[int, Score] = {}
        errors: list[str] = []

        async def one(stored: StoredArticle) -> None:
            async with limit:
                try:
                    score, usage = await score_article(
                        client, scoring_model, stored, names.get(stored.article.source_id, "")
                    )
                except Exception as exc:
                    errors.append(f"{type(exc).__name__}: {exc}")
                    return
                scores[stored.id] = score
                run.usage.append(usage)

        started = time.perf_counter()
        await asyncio.gather(*(one(stored) for stored in sample))
        run.seconds = time.perf_counter() - started
        if errors:
            run.error = f"{len(errors)} of {len(sample)} failed, first: {errors[0]}"
        return run, scores

    text_results, (scoring_run, scores) = await asyncio.gather(
        asyncio.gather(*(run_text(model) for model in text_models)), run_scoring()
    )
    return Comparison(
        created_at=now,
        sample=sample,
        source_names=names,
        text_runs=[run for run, _ in text_results],
        tags={run.model: tags for run, tags in text_results},
        scoring_run=scoring_run,
        scores=scores,
    )


def render_report(result: Comparison) -> str:
    n = len(result.sample)
    stamp = result.created_at.astimezone(VN_TZ).strftime("%d/%m/%Y %H:%M")
    lines = [
        f"# Model comparison - {stamp} GMT+7",
        "",
        f"{n} real articles from the last 48 hours, one request per text model "
        "and one per article for the scoring model.",
        "Monthly cost assumes about 800 articles a day.",
        "",
        "| Model | Result | Time | Tokens in / out | Cost | Est. per month |",
        "|---|---|---|---|---|---|",
    ]
    for run in [*result.text_runs, result.scoring_run]:
        covered = len(result.scores) if run is result.scoring_run else len(result.tags[run.model])
        status = f"{covered}/{n} articles" + (f" - {run.error}" if run.error else "")
        tokens_in, tokens_out = run.tokens
        monthly = run.cost / max(covered, 1) * ARTICLES_PER_MONTH
        lines.append(
            f"| `{run.model}` | {status} | {run.seconds:.0f}s | {tokens_in:,} / {tokens_out:,} "
            f"| ${run.cost:.5f} | ${monthly:.2f} |"
        )

    for index, stored in enumerate(result.sample, start=1):
        article = stored.article
        source = result.source_names.get(article.source_id, article.source_id)
        blurb = article.blurb[:220] + ("…" if len(article.blurb) > 220 else "")
        lines += [
            "",
            f"## {index}. [{article.title}]({article.url})",
            "",
            f"{source} · {article.region.upper()} · {article.lang}",
            "",
            f"> {blurb or '(no blurb in feed)'}",
            "",
            "| Model | Category | Country | Importance | Story key |",
            "|---|---|---|---|---|",
        ]
        for run in result.text_runs:
            tag = result.tags[run.model].get(stored.id)
            if tag:
                lines.append(
                    f"| {_short(run.model)} | {tag.category} | {tag.country} "
                    f"| {tag.importance} | `{tag.story_key}` |"
                )
            else:
                lines.append(f"| {_short(run.model)} | - | - | - | - |")
        score = result.scores.get(stored.id)
        if score:
            lines.append(
                f"| {_short(result.scoring_run.model)} | {score.category} "
                f"({score.category_confidence:.2f}) | - | {score.importance:.1f} "
                f"(conf {score.importance_confidence:.2f}), breaking {score.breaking:.2f} | - |"
            )
        lines.append("")
        for run in result.text_runs:
            tag = result.tags[run.model].get(stored.id)
            lines.append(f"- **{_short(run.model)}**: {tag.summary if tag else '(missing)'}")
    return "\n".join(lines) + "\n"


def _short(model: str) -> str:
    return model.split("/", 1)[-1]
