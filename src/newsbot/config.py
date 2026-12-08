"""Settings from the environment and the source list from sources.yaml."""

from datetime import tzinfo
from functools import cached_property
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from newsbot.timeutil import VN_TZ

Region = Literal["vn", "intl"]
Topic = Literal["general", "world", "finance", "tech", "games"]
Lang = Literal["vi", "en"]


class BreakingRules(BaseModel):
    """When a story goes to #breaking. Importance is on the 1-5 scale (Jev when available).

    A story qualifies when any rule matches, counting only articles published within
    `window_hours`:
    1. min_outlets or more outlets cover it and it is at least min_importance_for_coverage
       (the floor stops routine stories, like the daily VN-Index report, from firing daily);
    2. importance is at least importance_alone;
    3. importance is at least importance_with_support and either supporting_outlets
       outlets cover it or an editor-curated feed picked it.
    Rules 2 and 3 also need Jev's breaking probability of at least min_breaking_probability:
    on 2026-09-22 data it separated real events from opinion pieces, previews and verdicts
    that importance alone let through. Without a Jev score they do not fire, since the text
    model's importance runs high.
    """

    window_hours: float = 6
    min_outlets: int = 3
    min_importance_for_coverage: float = 3.0
    importance_alone: float = 4.5
    importance_with_support: float = 3.5
    supporting_outlets: int = 2
    min_breaking_probability: float = 0.5
    max_per_run: int = 5
    # A story is announced once; the same key is ignored for this long afterwards.
    announce_once_hours: float = 48


class ReactionRules(BaseModel):
    """How Discord reactions on the briefing become a picture of what the reader reads.

    The bot puts `seed` on every story so answering is one tap. Its own reaction is not
    counted. Anything outside `positive` and `negative` is ignored, so other people
    reacting with random emoji cannot skew the profile.
    """

    seed: list[str] = ["👍", "👎"]
    positive: list[str] = ["👍", "❤️", "🔥", "⭐"]
    negative: list[str] = ["👎", "💤", "🥱"]
    # Only recent posts are re-read. Reactions arriving later than this are missed, which
    # is fine: the profile is about habits, not about any one story.
    collect_days: int = 3
    # How far back the profile looks, and how little evidence it refuses to act on.
    profile_days: int = 30
    min_signals: int = 3
    max_topics: int = 4
    max_headlines: int = 5


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="NEWS_", env_file=".env", env_nested_delimiter="__", extra="ignore"
    )

    db_path: Path = Path("data/news.db")
    sources_path: Path = Path("sources.yaml")

    openrouter_api_key: SecretStr | None = None
    # Tried in order. DeepSeek won the 2026-09-22 comparison on grouping and accuracy at
    # about $0.25/month. Qwen free was dropped: rate-limited most of the time and returned
    # empty output when it did answer. On 2026-12-07 the free Nemotron 3 lost its last
    # full-precision host; in the 2026-12-08 comparison both replacements tagged 25/25, but
    # call a Vietnamese article on a global topic VN more often than DeepSeek (free 3, Lightning
    # 6 of 25). The paid Lightning, with three hosts, is there for when the free tier goes too.
    text_models: list[str] = [
        "deepseek/deepseek-v4-flash",
        "nvidia/nemotron-3.5-super-vl:free",
        "nvidia/nemotron-3.5-lightning",
    ]
    # Pinned version: a new Jev release would shift the scores our thresholds are tuned on.
    scoring_model: str = "typesafe/jev-1.13"

    breaking: BreakingRules = BreakingRules()
    # "live" posts #breaking to Discord; "dry-run" only records what it would have posted.
    # Live is the default so the scheduled job and a local run behave identically; announcing
    # a story key once (see announce_once_hours) is what keeps a local run from duplicating it.
    breaking_mode: Literal["dry-run", "live"] = "live"

    # One credential for everything we do to Discord. Channel ids are not secret; the
    # token is. Right-click a channel with Developer Mode on to copy its id.
    discord_bot_token: SecretStr | None = None
    discord_briefing_channel: str | None = None  # a forum channel
    discord_breaking_channel: str | None = None  # a text channel
    # Whose reactions shape the briefing. Without it every member's reactions count, which
    # is fine alone in a private server and wrong as soon as anyone else joins.
    discord_reader_id: str | None = None
    reactions: ReactionRules = ReactionRules()

    @field_validator("discord_briefing_channel", "discord_breaking_channel", "discord_reader_id")
    @classmethod
    def _is_a_snowflake(cls, value: str | None) -> str | None:
        if value is not None and not value.isdigit():
            raise ValueError(f"Discord id must be all digits, got {value!r}")
        return value

    @field_validator(
        "openrouter_api_key",
        "discord_bot_token",
        "discord_briefing_channel",
        "discord_breaking_channel",
        "discord_reader_id",
        mode="before",
    )
    @classmethod
    def _trim(cls, value: object) -> object:
        """Trim every credential, and read an empty one as not configured at all.

        These are all pasted by hand into a .env file or a GitHub Actions secret, so they
        pick up stray whitespace: a tab in front of an id copied out of a table, a newline
        behind a token copied out of a terminal. Both used to be fatal, the first at
        validation and the second as a 401 on every request.

        An empty value means not configured rather than an empty secret, which is what an
        unset GitHub Actions secret and `.env.example`'s own blank lines both look like.
        """
        if not isinstance(value, str):
            return value
        return value.strip() or None


class Source(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    name: str
    url: str
    region: Region
    topic: Topic
    lang: Lang
    # Publisher behind the feed. Feeds of one newsroom count as one outlet in coverage.
    outlet: str | None = None
    timezone: str | None = None
    editor_pick: bool = False
    max_items: int = Field(default=50, ge=1)
    enabled: bool = True

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                ZoneInfo(value)
            except ZoneInfoNotFoundError as exc:
                raise ValueError(f"unknown timezone {value!r}") from exc
        return value

    @property
    def outlet_id(self) -> str:
        return self.outlet or self.id

    @cached_property
    def tz(self) -> tzinfo:
        """Zone used for feed dates that carry no offset."""
        if self.timezone:
            return ZoneInfo(self.timezone)
        return VN_TZ if self.region == "vn" else ZoneInfo("UTC")


class SourceList(BaseModel):
    sources: list[Source]

    @field_validator("sources")
    @classmethod
    def _unique_ids(cls, sources: list[Source]) -> list[Source]:
        seen: set[str] = set()
        for source in sources:
            if source.id in seen:
                raise ValueError(f"duplicate source id {source.id!r}")
            seen.add(source.id)
        return sources


def load_sources(path: Path) -> list[Source]:
    with path.open(encoding="utf-8") as file:
        data = yaml.safe_load(file)
    return [source for source in SourceList.model_validate(data).sources if source.enabled]
