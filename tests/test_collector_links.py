"""Feed URL resolution through the real parser with an in-memory HTTP response."""

import gzip
from datetime import datetime, timezone
from urllib.error import HTTPError
from xml.sax.saxutils import quoteattr

import pytest

import collector


_NOW = datetime(2026, 9, 7, 16, tzinfo=timezone.utc)
_FINAL_URL = "https://publisher.example/feeds/current.xml"


class _Response:
    def __init__(self, payload, url=_FINAL_URL, headers=None):
        self.payload = payload
        self.url = url
        self.headers = headers or {"Content-Type": "application/xml"}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def geturl(self):
        return self.url

    def read(self, limit):
        return self.payload[:limit]


def _feed(link, kind="atom", feed_base="", entry_base="", link_base=""):
    def base(value):
        return f" xml:base={quoteattr(value)}" if value else ""

    if kind == "rss":
        return (
            f'<rss version="2.0"{base(feed_base)}><channel><title>Feed</title>'
            f'<item{base(entry_base)}><title>Story</title>'
            f'<link{base(link_base)}>{link}</link>'
            '<pubDate>Mon, 07 Sep 2026 15:00:00 GMT</pubDate>'
            '</item></channel></rss>'
        ).encode()
    return (
        f'<feed xmlns="http://www.w3.org/2005/Atom"{base(feed_base)}>'
        '<title>Feed</title><id>urn:feed</id><updated>2026-09-07T15:00:00Z</updated>'
        f'<entry{base(entry_base)}><title>Story</title><id>urn:story</id>'
        f'<link href={quoteattr(link)}{base(link_base)}/>'
        '<updated>2026-09-07T15:00:00Z</updated></entry></feed>'
    ).encode()


def _collect(monkeypatch, responses, workers=1):
    monkeypatch.setattr(collector, "_now", lambda: _NOW)
    monkeypatch.setattr(collector, "RSS_MAX_WORKERS", workers)
    monkeypatch.setattr(
        collector, "_load_feeds",
        lambda: {url: {"source": url, "category": "All"} for url in responses},
    )

    def open_response(request, timeout):
        assert timeout == collector.RSS_TIMEOUT
        return responses[request.full_url]

    monkeypatch.setattr(collector, "urlopen", open_response)
    return collector.collect_items_with_stats()


@pytest.mark.parametrize("kind", ["atom", "rss"])
@pytest.mark.parametrize(
    "link,content_location,feed_base,entry_base,link_base,expected",
    [
        ("/story", None, "", "", "", "https://publisher.example/story"),
        ("story", None, "", "", "", "https://publisher.example/feeds/story"),
        ("//other.example/story", None, "", "", "", "https://other.example/story"),
        ("https://other.example/story", None, "", "", "", "https://other.example/story"),
        ("story", "../archive/feed.xml", "", "", "", "https://publisher.example/archive/story"),
        ("story", "https://mirror.example/news/feed.xml", "", "", "", "https://mirror.example/news/story"),
        ("story", None, "../articles/", "section/", "../latest/", "https://publisher.example/articles/latest/story"),
        ("story", "https://mirror.example/news/feed.xml", "../articles/", "", "", "https://mirror.example/articles/story"),
        ("story", None, "https://canonical.example/", "", "", "https://canonical.example/story"),
    ],
    ids=[
        "root-relative", "path-relative", "scheme-relative", "absolute",
        "relative-content-location", "absolute-content-location",
        "nested-xml-base", "xml-base-over-content-location", "absolute-xml-base",
    ],
)
def test_collect_resolves_links_against_final_response(
    monkeypatch, kind, link, content_location, feed_base, entry_base, link_base, expected,
):
    headers = {"Content-Type": "application/xml"}
    if content_location:
        headers["Content-Location"] = content_location
    response = _Response(_feed(link, kind, feed_base, entry_base, link_base), headers=headers)

    items, stats = _collect(
        monkeypatch, {"https://old.example/redirected/feed.xml": response},
    )

    assert [(item["link"], item["id"]) for item in items] == [(expected, expected)]
    assert stats == {
        "feeds_total": 1, "feeds_succeeded": 1, "feeds_failed": 0,
        "items_collected": 1, "feed_errors": [],
    }


@pytest.mark.parametrize("workers", [1, 2])
def test_identical_relative_paths_on_different_origins_have_distinct_ids(monkeypatch, workers):
    responses = {
        f"https://{host}/feed.xml": _Response(_feed("/story"), f"https://{host}/feed.xml")
        for host in ("one.example", "two.example")
    }

    items, stats = _collect(monkeypatch, responses, workers)

    assert {item["id"] for item in items} == {
        "https://one.example/story", "https://two.example/story",
    }
    assert {item["link"] for item in items} == {item["id"] for item in items}
    assert stats["items_collected"] == stats["feeds_succeeded"] == 2
    assert stats["feed_errors"] == []


def test_xml_base_does_not_leak_to_sibling_entries(monkeypatch):
    payload = b'''<feed xmlns="http://www.w3.org/2005/Atom">
      <title>Feed</title><id>urn:feed</id><updated>2026-09-07T15:00:00Z</updated>
      <entry xml:base="../special/"><title>First</title><id>urn:first</id>
        <link href="story"/><updated>2026-09-07T15:00:00Z</updated></entry>
      <entry><title>Second</title><id>urn:second</id>
        <link href="story"/><updated>2026-09-07T15:00:00Z</updated></entry>
    </feed>'''

    items, _stats = _collect(monkeypatch, {"https://old.example/feed": _Response(payload)})

    assert [item["link"] for item in items] == [
        "https://publisher.example/special/story",
        "https://publisher.example/feeds/story",
    ]


def test_feed_size_limit_still_reports_a_fetch_failure(monkeypatch):
    monkeypatch.setattr(collector, "RSS_MAX_FEED_BYTES", 10)

    items, stats = _collect(
        monkeypatch, {"https://old.example/feed": _Response(_feed("/story"))},
    )

    assert items == []
    assert stats["feeds_failed"] == 1
    assert stats["feeds_succeeded"] == stats["items_collected"] == 0
    assert "exceeded max size (10 bytes)" in stats["feed_errors"][0]["error"]


_FEED_URL = "https://publisher.example/feed"


@pytest.mark.parametrize("declared", [True, False])
def test_gzip_compressed_feed_is_decompressed(monkeypatch, declared):
    headers = {"Content-Type": "application/xml"}
    if declared:
        headers["Content-Encoding"] = "gzip"
    body = gzip.compress(_feed("https://publisher.example/story", kind="rss"))

    items, stats = _collect(monkeypatch, {_FEED_URL: _Response(body, headers=headers)})

    assert [item["link"] for item in items] == ["https://publisher.example/story"]
    assert stats["feeds_failed"] == 0


def test_gzip_feed_from_the_fallback_user_agent_request_is_decompressed(monkeypatch):
    body = gzip.compress(_feed("https://publisher.example/story", kind="rss"))
    user_agents = []

    def open_response(request, timeout):
        user_agents.append(request.get_header("User-agent"))
        if len(user_agents) == 1:
            raise HTTPError(request.full_url, 403, "Forbidden", {}, None)
        return _Response(body)

    monkeypatch.setattr(collector, "_now", lambda: _NOW)
    monkeypatch.setattr(collector, "RSS_MAX_WORKERS", 1)
    monkeypatch.setattr(
        collector, "_load_feeds", lambda: {_FEED_URL: {"source": "Gated", "category": "All"}}
    )
    monkeypatch.setattr(collector, "urlopen", open_response)

    items, stats = collector.collect_items_with_stats()

    assert user_agents == [collector.RSS_USER_AGENT, collector.RSS_FALLBACK_USER_AGENT]
    assert [item["link"] for item in items] == ["https://publisher.example/story"]
    assert stats["feeds_failed"] == 0


def test_gzip_feed_that_expands_past_the_size_limit_is_rejected(monkeypatch):
    monkeypatch.setattr(collector, "RSS_MAX_FEED_BYTES", 2_000)
    body = gzip.compress(b"<rss>" + b"x" * 50_000 + b"</rss>")
    assert len(body) < 2_000

    items, stats = _collect(monkeypatch, {_FEED_URL: _Response(body)})

    assert items == []
    assert stats["feeds_failed"] == 1
    assert "exceeded max size" in stats["feed_errors"][0]["error"]


def test_multi_member_gzip_feed_is_read_in_full(monkeypatch):
    feed = _feed("https://publisher.example/story", kind="rss")
    body = gzip.compress(feed[:40]) + gzip.compress(feed[40:])

    items, stats = _collect(monkeypatch, {_FEED_URL: _Response(body)})

    assert [item["link"] for item in items] == ["https://publisher.example/story"]
    assert stats["feeds_failed"] == 0


def test_truncated_gzip_feed_is_a_feed_failure(monkeypatch):
    body = gzip.compress(_feed("https://publisher.example/story", kind="rss"))[:-12]

    items, stats = _collect(monkeypatch, {_FEED_URL: _Response(body)})

    assert items == []
    assert stats["feeds_failed"] == 1
    assert stats["feed_errors"][0]["error"]


def test_gzip_decompression_is_bounded_by_the_size_limit(monkeypatch):
    read_sizes = []

    class SpyGzipFile(gzip.GzipFile):
        def read(self, size=-1):
            read_sizes.append(size)
            return super().read(size)

    monkeypatch.setattr(collector.gzip, "GzipFile", SpyGzipFile)
    body = gzip.compress(_feed("https://publisher.example/story", kind="rss"))

    _collect(monkeypatch, {_FEED_URL: _Response(body)})

    assert read_sizes == [collector.RSS_MAX_FEED_BYTES + 1]


def test_feed_error_without_a_message_reports_its_type(monkeypatch):
    def open_response(request, timeout):
        raise ValueError()

    monkeypatch.setattr(collector, "_now", lambda: _NOW)
    monkeypatch.setattr(collector, "RSS_MAX_WORKERS", 1)
    monkeypatch.setattr(
        collector, "_load_feeds", lambda: {_FEED_URL: {"source": "Quiet", "category": "All"}}
    )
    monkeypatch.setattr(collector, "urlopen", open_response)

    _items, stats = collector.collect_items_with_stats()

    assert stats["feed_errors"] == [{"source": "Quiet", "error": "ValueError"}]
