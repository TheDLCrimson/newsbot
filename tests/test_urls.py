from newsbot.urls import clean_url, encode_url, is_usable, url_key


def test_clean_url_drops_tracking_and_fragment() -> None:
    url = "HTTPS://VnExpress.net/tin-1.html?utm_source=rss&utm_medium=feed&id=5#comments"
    assert clean_url(url) == "https://vnexpress.net/tin-1.html?id=5"


def test_clean_url_keeps_meaningful_params() -> None:
    assert clean_url("https://hnrss.org/item?id=123") == "https://hnrss.org/item?id=123"


def test_url_key_ignores_scheme_www_slash_and_param_order() -> None:
    variants = [
        "https://www.example.com/news/a/?b=2&a=1",
        "http://example.com/news/a?a=1&b=2&utm_campaign=x",
        "https://example.com/news/a?a=1&b=2#top",
    ]
    assert len({url_key(url) for url in variants}) == 1


def test_url_key_distinguishes_articles() -> None:
    assert url_key("https://example.com/a") != url_key("https://example.com/b")
    assert url_key("https://example.com/item?id=1") != url_key("https://example.com/item?id=2")


def test_encode_url_escapes_characters_discord_rejects() -> None:
    # Vietstock serves image paths with spaces; Discord refuses the whole message for it.
    assert encode_url("https://img.example/avata 8_1.jpg") == "https://img.example/avata%208_1.jpg"
    # Already-valid URLs, including percent escapes and queries, are left alone.
    for url in [
        "https://example.com/a/b?c=1&d=2#x",
        "https://example.com/a%20b",
        "https://example.com/tin-t%E1%BB%A9c/b%C3%A1o",
    ]:
        assert encode_url(url) == url


def test_is_usable() -> None:
    assert is_usable("https://example.com/a")
    assert not is_usable("https://example.com/a b")
    assert not is_usable("//example.com/a")
    assert not is_usable("data:image/png;base64,AAAA")


def test_clean_url_escapes_too() -> None:
    assert clean_url("https://example.com/a b?utm_source=x") == "https://example.com/a%20b"
