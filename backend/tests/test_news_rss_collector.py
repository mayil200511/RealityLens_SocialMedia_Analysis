"""Mocked catalog, parser, and transport tests for RSS/Atom collection."""

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

import app.collections.news_rss as rss_module
from app.collections.contracts import SafeSourceErrorCode, SourceOutcomeStatus
from app.collections.news_rss import (
    NewsRssCollector,
    NewsRssRequestError,
    SecureNewsRssTransport,
    parse_feed_catalog,
)
from app.core.config import Settings, generate_auth_secret


FEED_URL = "https://feeds.publisher.test/news.xml"


def snapshot():
    return {
        "interpretation": {
            "original_query": "Samsung Galaxy S26 reviews",
            "intent": "product_reviews",
            "subjects": [{"name": "Samsung Galaxy S26", "subject_type": "product", "context": "smartphone reviews", "aspects": ["camera"]}],
            "interpretation_version": "6.1",
        }
    }


def catalog(*, two_feeds=False, article_hosts=None):
    entries = [{
        "publisher": "Configured Publisher",
        "url": FEED_URL,
        "subject_terms": ["Samsung"],
        "article_hosts": article_hosts or [],
    }]
    if two_feeds:
        entries.append({"publisher": "Second Publisher", "url": "https://other.publisher.test/rss", "subject_terms": ["Galaxy"]})
    return json.dumps(entries)


def settings(catalog_json=None):
    return Settings(_env_file=None, auth_secret_key=generate_auth_secret(), news_rss_feed_catalog=catalog_json)


class MockTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def fetch(self, url, timeout, max_bytes):
        self.calls.append((url, timeout, max_bytes))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def test_missing_feed_catalog_returns_unavailable_without_network_requests():
    transport = MockTransport([])

    outcome = NewsRssCollector(settings(), transport).collect(snapshot())

    assert outcome.status == SourceOutcomeStatus.UNAVAILABLE
    assert outcome.records == ()
    assert outcome.error_codes == (SafeSourceErrorCode.CONTENT_UNAVAILABLE,)
    assert transport.calls == []


def test_no_matching_configured_feed_has_distinct_diagnostic_without_network_requests():
    transport = MockTransport([])
    configuration = snapshot()
    configuration["interpretation"]["original_query"] = "Tesla market update"
    configuration["interpretation"]["subjects"][0]["name"] = "Tesla"

    outcome = NewsRssCollector(settings(catalog()), transport).collect(configuration)

    assert outcome.status == SourceOutcomeStatus.UNAVAILABLE
    assert outcome.records == ()
    assert outcome.error_codes == (SafeSourceErrorCode.NO_MATCHING_FEED,)
    assert transport.calls == []


def test_project_feed_catalog_parses_and_selects_space_feeds():
    env_example = Path(__file__).resolve().parents[2] / ".env.example"
    catalog_line = next(
        line for line in env_example.read_text(encoding="utf-8").splitlines()
        if line.startswith("REALITYLENS_NEWS_RSS_FEED_CATALOG=")
    )
    configured = catalog_line.split("=", 1)[1]
    feeds = parse_feed_catalog(configured)
    configuration = snapshot()
    configuration["interpretation"]["original_query"] = "SpaceX launch coverage"
    configuration["interpretation"]["subjects"][0]["name"] = "SpaceX"
    configuration["interpretation"]["subjects"][0]["context"] = "SpaceX launch"
    transport = MockTransport([
        RSS.replace(b"Samsung Galaxy S26", b"SpaceX Falcon 9").replace(
            b"https://feeds.publisher.test", b"https://spacenews.com"
        ),
        ATOM.replace(b"Samsung Galaxy S26", b"SpaceX Starship").replace(
            b"https://feeds.publisher.test/story/2", b"https://www.space.com/story/2"
        ),
    ])

    outcome = NewsRssCollector(settings(configured), transport).collect(configuration)

    assert [feed.publisher for feed in feeds] == ["SpaceNews", "Space.com"]
    assert outcome.status == SourceOutcomeStatus.SUCCESS
    assert len(outcome.records) == 2
    assert [call[0] for call in transport.calls] == [feed.url for feed in feeds]


RSS = b'''<?xml version="1.0"?><rss version="2.0"><channel><title>Publisher Feed</title>
<item><title>Samsung Galaxy S26 review</title><description><![CDATA[Great <b>camera</b> summary]]></description>
<link>https://feeds.publisher.test/story/1</link><guid>story-1</guid><pubDate>Mon, 30 Nov 2026 12:00:00 GMT</pubDate></item></channel></rss>'''
ATOM = b'''<feed xmlns="http://www.w3.org/2005/Atom"><title>Atom Publisher</title><entry>
<title>Samsung Galaxy S26 first impressions</title><summary>A short summary</summary>
<link rel="self" href="https://feeds.publisher.test/rss.xml"/>
<link href="https://feeds.publisher.test/story/2"/><id>tag:publisher.test,2026:2</id>
<updated>2026-11-30T12:30:00+05:30</updated></entry></feed>'''


def test_rss_extracts_allowlisted_metadata_and_normalizes_date():
    transport = MockTransport([RSS])
    outcome = NewsRssCollector(settings(catalog()), transport).collect(snapshot())
    assert outcome.status == SourceOutcomeStatus.SUCCESS
    assert len(outcome.records) == 1
    record = outcome.records[0]
    assert record.title == "Samsung Galaxy S26 review"
    assert record.publisher == "Publisher Feed"
    assert record.description == "Great camera summary"
    assert record.article_url == "https://feeds.publisher.test/story/1"
    assert record.guid == "story-1"
    assert record.published_at == datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
    assert record.retrieved_at.tzinfo == timezone.utc
    assert record.full_text is None
    assert transport.calls == [(FEED_URL, 15.0, 2 * 1024 * 1024)]


def test_atom_extracts_namespaced_fields_and_uses_allowed_article_host():
    configured = catalog(article_hosts=["www.publisher.test"])
    payload = ATOM.replace(b"feeds.publisher.test/story/2", b"www.publisher.test/story/2")
    outcome = NewsRssCollector(settings(configured), MockTransport([payload])).collect(snapshot())
    assert outcome.status == SourceOutcomeStatus.SUCCESS
    record = outcome.records[0]
    assert record.publisher == "Atom Publisher"
    assert record.guid == "tag:publisher.test,2026:2"
    assert record.article_url == "https://www.publisher.test/story/2"
    assert record.published_at == datetime(2026, 11, 30, 7, tzinfo=timezone.utc)


def test_missing_optional_fields_are_safe_and_malformed_date_is_partial():
    payload = b"<rss><channel><item><title>Samsung news</title><description>Summary</description><pubDate>not a date</pubDate></item></channel></rss>"
    outcome = NewsRssCollector(settings(catalog()), MockTransport([payload])).collect(snapshot())
    assert outcome.status == SourceOutcomeStatus.PARTIAL
    record = outcome.records[0]
    assert record.guid is None
    assert record.article_url is None
    assert record.published_at is None
    assert record.title == "Samsung news"
    assert SafeSourceErrorCode.CONTENT_UNAVAILABLE in outcome.error_codes


def test_duplicate_guid_is_deduplicated():
    payload = b"""<rss><channel>
      <item><title>Samsung item one</title><guid>same-id</guid></item>
      <item><title>Samsung item duplicate</title><guid>same-id</guid></item>
    </channel></rss>"""
    outcome = NewsRssCollector(settings(catalog()), MockTransport([payload])).collect(snapshot())
    assert outcome.status == SourceOutcomeStatus.SUCCESS
    assert len(outcome.records) == 1
    assert outcome.records[0].title == "Samsung item one"


def test_malformed_xml_returns_safe_failed_outcome():
    outcome = NewsRssCollector(settings(catalog()), MockTransport([b"<rss><channel>"])).collect(snapshot())
    assert outcome.status == SourceOutcomeStatus.FAILED
    assert outcome.error_codes == (SafeSourceErrorCode.INVALID_FEED,)


def test_dtd_and_external_entity_documents_are_rejected():
    payload = b'<!DOCTYPE rss [<!ENTITY x SYSTEM "file:///secret">]><rss><channel/></rss>'
    outcome = NewsRssCollector(settings(catalog()), MockTransport([payload])).collect(snapshot())
    assert outcome.status == SourceOutcomeStatus.FAILED
    assert outcome.error_codes == (SafeSourceErrorCode.INVALID_FEED,)


def test_unsafe_article_url_is_omitted_and_marks_partial():
    payload = b"<rss><channel><item><title>Samsung update</title><link>http://127.0.0.1/admin</link></item></channel></rss>"
    outcome = NewsRssCollector(settings(catalog()), MockTransport([payload])).collect(snapshot())
    assert outcome.status == SourceOutcomeStatus.PARTIAL
    assert outcome.records[0].article_url is None
    assert outcome.error_codes == (SafeSourceErrorCode.POLICY_BLOCKED,)


@pytest.mark.parametrize("response,code", [
    (NewsRssRequestError(SafeSourceErrorCode.TIMEOUT), SafeSourceErrorCode.TIMEOUT),
    (NewsRssRequestError(SafeSourceErrorCode.NETWORK_ERROR), SafeSourceErrorCode.NETWORK_ERROR),
    (b"x" * (2 * 1024 * 1024 + 1), SafeSourceErrorCode.RESPONSE_TOO_LARGE),
], ids=["timeout", "network", "oversized"])
def test_timeout_network_and_oversized_responses_are_safe(response, code):
    outcome = NewsRssCollector(settings(catalog()), MockTransport([response])).collect(snapshot())
    assert outcome.status == SourceOutcomeStatus.FAILED
    assert outcome.error_codes == (code,)


def test_partial_results_survive_failure_of_another_allowlisted_feed():
    transport = MockTransport([RSS, NewsRssRequestError(SafeSourceErrorCode.TIMEOUT)])
    outcome = NewsRssCollector(settings(catalog(two_feeds=True)), transport).collect(snapshot())
    assert outcome.status == SourceOutcomeStatus.PARTIAL
    assert len(outcome.records) == 1
    assert outcome.error_codes == (SafeSourceErrorCode.TIMEOUT,)


def test_redirect_is_rejected_without_following_it(monkeypatch):
    monkeypatch.setattr(rss_module, "_resolve_public", lambda _host: ("93.184.216.34",))
    class Response:
        status = 302
        def read(self, _size):
            return b""
    class Connection:
        def __init__(self, *_args):
            self.requested = False
        def request(self, *_args, **_kwargs):
            self.requested = True
        def getresponse(self):
            return Response()
        def close(self):
            pass
    connection = Connection()
    monkeypatch.setattr(rss_module, "_PinnedHTTPSConnection", lambda *_args: connection)
    with pytest.raises(NewsRssRequestError) as error:
        SecureNewsRssTransport().fetch(FEED_URL, 2, 100)
    assert error.value.code == SafeSourceErrorCode.POLICY_BLOCKED
    assert connection.requested


@pytest.mark.parametrize("status", [401, 403])
def test_http_access_denial_is_not_reported_as_invalid_feed(status, monkeypatch):
    monkeypatch.setattr(rss_module, "_resolve_public", lambda _host: ("93.184.216.34",))

    class Response:
        def __init__(self):
            self.status = status

    class Connection:
        def request(self, *_args, **_kwargs):
            pass
        def getresponse(self):
            return Response()
        def close(self):
            pass

    monkeypatch.setattr(rss_module, "_PinnedHTTPSConnection", lambda *_args: Connection())
    with pytest.raises(NewsRssRequestError) as error:
        SecureNewsRssTransport().fetch(FEED_URL, 2, 100)

    assert error.value.code == SafeSourceErrorCode.ACCESS_DENIED


def test_private_dns_result_is_blocked_before_connect(monkeypatch):
    monkeypatch.setattr(rss_module.socket, "getaddrinfo", lambda *_args, **_kwargs: [(None, None, None, None, ("127.0.0.1", 443))])
    with pytest.raises(NewsRssRequestError) as error:
        SecureNewsRssTransport().fetch(FEED_URL, 2, 100)
    assert error.value.code == SafeSourceErrorCode.POLICY_BLOCKED


def test_transport_stops_reading_at_response_cap_plus_one(monkeypatch):
    monkeypatch.setattr(rss_module, "_resolve_public", lambda _host: ("93.184.216.34",))
    observed = {}

    class Response:
        status = 200
        def read(self, size):
            observed["read_size"] = size
            return b"x" * size

    class Connection:
        def __init__(self, *_args):
            pass
        def request(self, *_args, **_kwargs):
            pass
        def getresponse(self):
            return Response()
        def close(self):
            pass

    monkeypatch.setattr(rss_module, "_PinnedHTTPSConnection", Connection)
    with pytest.raises(NewsRssRequestError) as error:
        SecureNewsRssTransport().fetch(FEED_URL, 2, 100)
    assert error.value.code == SafeSourceErrorCode.RESPONSE_TOO_LARGE
    assert observed["read_size"] == 101


def test_catalog_rejects_http_and_duplicate_feed_urls():
    with pytest.raises(ValueError):
        parse_feed_catalog(json.dumps([{"publisher": "x", "url": "http://publisher.test/feed", "subject_terms": ["Samsung"]}]))
    duplicate = [{"publisher": "x", "url": FEED_URL, "subject_terms": ["Samsung"]}] * 2
    with pytest.raises(ValueError):
        parse_feed_catalog(json.dumps(duplicate))
