from collections.abc import Iterator
from datetime import UTC, datetime

import pytest

from newsbot.config import Source
from newsbot.store import Store

NOW = datetime(2026, 9, 22, 15, 0, tzinfo=UTC)


@pytest.fixture
def store() -> Iterator[Store]:
    with Store(":memory:") as db:
        yield db


@pytest.fixture
def vn_source() -> Source:
    return Source(
        id="vn-test",
        name="VN Test",
        url="https://vn.example/rss",
        region="vn",
        topic="general",
        lang="vi",
        max_items=3,
    )
