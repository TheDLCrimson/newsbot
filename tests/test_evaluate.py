from dataclasses import replace

from test_tagging import ARTICLES

from newsbot.evaluate import pick_sample
from newsbot.models import StoredArticle


def make(i: int, region: str, topic: str, blurb: str = "b") -> StoredArticle:
    base = ARTICLES[0]
    return StoredArticle(i, replace(base.article, region=region, topic=topic, blurb=blurb))


def test_sample_spreads_across_groups_and_prefers_blurbs() -> None:
    articles = [make(i, "vn", "finance") for i in range(10)]
    articles += [make(100, "intl", "games", blurb=""), make(101, "intl", "games")]
    articles += [make(200, "intl", "tech")]

    sample = pick_sample(articles, 3, seed=1)

    groups = {(s.article.region, s.article.topic) for s in sample}
    assert groups == {("vn", "finance"), ("intl", "games"), ("intl", "tech")}
    assert 100 not in [s.id for s in sample]


def test_sample_is_deterministic_and_bounded() -> None:
    articles = [make(i, "vn", "finance") for i in range(10)]
    assert pick_sample(articles, 4, seed=5) == pick_sample(articles, 4, seed=5)
    assert len(pick_sample(articles, 50, seed=5)) == 10
