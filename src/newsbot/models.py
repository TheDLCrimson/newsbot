from dataclasses import dataclass
from datetime import datetime

# Interest runs 1 to 5, like importance. 3 means the reader pulls neither way.
NEUTRAL_INTEREST = 3


@dataclass(frozen=True, slots=True)
class Article:
    url: str
    url_key: str
    source_id: str
    region: str
    topic: str
    lang: str
    title: str
    blurb: str
    image_url: str | None
    published_at: datetime


@dataclass(frozen=True, slots=True)
class Tag:
    """Text model output for one article."""

    category: str
    country: str
    importance: int  # 1 to 5
    summary: str  # English
    story_key: str
    model: str
    # How likely this reader is to open it, as opposed to how important it is in general.
    # Last, with a default, so rows tagged before it existed still load.
    interest: int = NEUTRAL_INTEREST


@dataclass(frozen=True, slots=True)
class Score:
    """Decision model (Jev) output for one article."""

    importance: float  # 1.0 to 5.0, probability-weighted
    importance_confidence: float
    category: str
    category_confidence: float
    breaking: float  # probability 0 to 1


@dataclass(frozen=True, slots=True)
class StoredArticle:
    id: int
    article: Article
    tag: Tag | None = None
    score: Score | None = None

    @property
    def importance(self) -> float | None:
        """Jev's calibrated score when available, else the text model's rating."""
        if self.score:
            return self.score.importance
        return float(self.tag.importance) if self.tag else None
