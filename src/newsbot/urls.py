"""URL normalization, used to recognize the same article across fetches."""

from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

# Everything RFC 3986 allows unescaped; anything else (a space, say) gets percent-encoded.
_URL_SAFE = ":/?#[]@!$&'()*+,;=%~"

_TRACKING_PREFIXES = ("utm_",)
_TRACKING_PARAMS = frozenset(
    {
        "fbclid",
        "gclid",
        "mc_cid",
        "mc_eid",
        "ocid",
        "cmpid",
        "guccounter",
        "guce_referrer",
        # Seen in real feeds: BBC and Al Jazeera
        "at_medium",
        "at_campaign",
        "traffic_source",
    }
)


def encode_url(url: str) -> str:
    """Escape characters that make a URL invalid. Vietstock serves image paths with spaces,
    which Discord rejects."""
    return quote(url.strip(), safe=_URL_SAFE)


def is_usable(url: str) -> bool:
    return url.startswith(("http://", "https://")) and not any(c.isspace() for c in url)


def clean_url(url: str) -> str:
    """Drop tracking parameters and the fragment, keeping the link usable."""
    parts = urlsplit(encode_url(url))
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() not in _TRACKING_PARAMS and not key.lower().startswith(_TRACKING_PREFIXES)
    ]
    return urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), parts.path, urlencode(query), "")
    )


def url_key(url: str) -> str:
    """Identity of an article: scheme, "www." and trailing slashes do not matter."""
    parts = urlsplit(clean_url(url))
    host = parts.netloc.removeprefix("www.")
    path = parts.path.rstrip("/") or "/"
    query = urlencode(sorted(parse_qsl(parts.query, keep_blank_values=True)))
    return f"{host}{path}?{query}" if query else f"{host}{path}"
