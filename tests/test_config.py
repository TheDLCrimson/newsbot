from pathlib import Path

import pytest
from pydantic import ValidationError

from newsbot.config import Settings, load_sources
from newsbot.timeutil import VN_TZ

REPO_SOURCES = Path(__file__).parent.parent / "sources.yaml"


def test_repo_sources_file_is_valid() -> None:
    sources = load_sources(REPO_SOURCES)
    assert len(sources) >= 20
    assert {s.region for s in sources} == {"vn", "intl"}


def test_default_timezone_follows_region() -> None:
    sources = {s.id: s for s in load_sources(REPO_SOURCES)}
    assert sources["tuoitre-home"].tz == VN_TZ
    assert str(sources["bbc-world"].tz) == "UTC"


def write(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "sources.yaml"
    path.write_text(body, encoding="utf-8")
    return path


BASE = "  - {id: %s, name: n, url: https://x.example, region: vn, topic: tech, lang: vi%s}\n"


def test_rejects_duplicate_ids(tmp_path: Path) -> None:
    path = write(tmp_path, "sources:\n" + BASE % ("a", "") + BASE % ("a", ""))
    with pytest.raises(ValidationError, match="duplicate source id"):
        load_sources(path)


def test_rejects_unknown_timezone(tmp_path: Path) -> None:
    path = write(tmp_path, "sources:\n" + BASE % ("a", ", timezone: Mars/Olympus"))
    with pytest.raises(ValidationError, match="unknown timezone"):
        load_sources(path)


def test_disabled_sources_are_skipped(tmp_path: Path) -> None:
    path = write(tmp_path, "sources:\n" + BASE % ("a", ", enabled: false") + BASE % ("b", ""))
    assert [s.id for s in load_sources(path)] == ["b"]


def test_blank_secrets_count_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    # An unset GitHub Actions secret, and `.env.example`'s own empty lines, arrive as "".
    monkeypatch.setenv("NEWS_DISCORD_BOT_TOKEN", "")
    monkeypatch.setenv("NEWS_OPENROUTER_API_KEY", "  ")
    monkeypatch.setenv("NEWS_DISCORD_BREAKING_CHANNEL", "123456789")
    settings = Settings(_env_file=None)
    assert settings.discord_bot_token is None
    assert settings.openrouter_api_key is None
    assert settings.discord_breaking_channel == "123456789"


def test_a_channel_id_must_be_a_snowflake(monkeypatch: pytest.MonkeyPatch) -> None:
    # A webhook URL pasted into the channel setting is the mistake worth catching.
    monkeypatch.setenv("NEWS_DISCORD_BRIEFING_CHANNEL", "https://discord.com/api/webhooks/1/t")
    with pytest.raises(ValidationError, match="Discord id must be all digits"):
        Settings(_env_file=None)


def test_pasted_whitespace_is_trimmed(monkeypatch: pytest.MonkeyPatch) -> None:
    # A real failure: an id copied out of a table carried a leading tab into a GitHub
    # Actions variable, and the job died on startup before fetching anything.
    monkeypatch.setenv("NEWS_DISCORD_READER_ID", "\t100000000000000001")
    monkeypatch.setenv("NEWS_DISCORD_BRIEFING_CHANNEL", " 100000000000000002 ")
    monkeypatch.setenv("NEWS_DISCORD_BOT_TOKEN", "a-token\n")
    settings = Settings(_env_file=None)

    assert settings.discord_reader_id == "100000000000000001"
    assert settings.discord_briefing_channel == "100000000000000002"
    assert settings.discord_bot_token is not None
    assert settings.discord_bot_token.get_secret_value() == "a-token"


def test_breaking_is_live_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NEWS_BREAKING_MODE", raising=False)
    assert Settings(_env_file=None).breaking_mode == "live"
