"""Allowlisted, temporary RSS/Atom article metadata collection.

Feed URLs are supplied by trusted deployment configuration. This module has no
embedded publisher URLs and never fetches article pages.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import html
import http.client
import ipaddress
import json
import re
import socket
from typing import Any, Protocol
from urllib.parse import urlsplit
from xml.etree import ElementTree
from xml.parsers import expat

from pydantic import ValidationError

from app.collections.contracts import (
    CollectionSource,
    NewsRssArticleRecord,
    SafeSourceErrorCode,
    SourceOutcome,
    SourceOutcomeStatus,
)
from app.core.config import Settings
from app.schemas.analyses import ConfirmedAnalysisConfiguration

_USER_AGENT = "RealityLens/0.1 (RSS metadata collector)"
_TAG = re.compile(r"<[^>]*>")


class NewsRssRequestError(Exception):
    """Transport failure containing only an allowlisted safe code."""

    def __init__(self, code: SafeSourceErrorCode) -> None:
        self.code = code
        super().__init__(code.value)


@dataclass(frozen=True, slots=True)
class NewsRssFeed:
    publisher: str
    url: str
    subject_terms: tuple[str, ...]
    article_hosts: tuple[str, ...] = ()


def validate_https_url(url: str) -> Any:
    """Reject non-HTTPS URLs, credentials, fragments and nonstandard ports."""
    try:
        parsed = urlsplit(url.strip())
        port = parsed.port
    except (ValueError, AttributeError):
        raise ValueError("Invalid feed URL.") from None
    if (
        parsed.scheme.casefold() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or port not in (None, 443)
    ):
        raise ValueError("Feed URLs must be HTTPS without credentials or custom ports.")
    return parsed


def parse_feed_catalog(raw: str | None) -> tuple[NewsRssFeed, ...]:
    """Parse the trusted JSON allowlist. URLs are never discovered from queries."""
    if raw is None or not raw.strip():
        return ()
    if len(raw) > 1_000_000:
        raise ValueError("Feed catalog is too large.")
    try:
        items = json.loads(raw)
    except (ValueError, TypeError):
        raise ValueError("Feed catalog is invalid.") from None
    if not isinstance(items, list) or len(items) > 100:
        raise ValueError("Feed catalog must be a list of at most 100 entries.")
    feeds: list[NewsRssFeed] = []
    seen_urls: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Feed catalog entry is invalid.")
        publisher, url, terms = item.get("publisher"), item.get("url"), item.get("subject_terms")
        article_hosts = item.get("article_hosts", [])
        if (
            not isinstance(publisher, str) or not publisher.strip() or len(publisher) > 200
            or not isinstance(url, str) or len(url) > 2048
            or not isinstance(terms, list) or not terms or len(terms) > 50
            or any(not isinstance(term, str) or not term.strip() or len(term) > 200 for term in terms)
            or not isinstance(article_hosts, list) or len(article_hosts) > 20
            or any(not isinstance(host, str) or not host.strip() or "/" in host or ":" in host for host in article_hosts)
        ):
            raise ValueError("Feed catalog entry is invalid.")
        parsed = validate_https_url(url)
        normalized_url = parsed.geturl()
        if normalized_url in seen_urls:
            raise ValueError("Feed URLs must be unique in the catalog.")
        seen_urls.add(normalized_url)
        feeds.append(NewsRssFeed(publisher.strip(), normalized_url, tuple(term.strip() for term in terms), tuple(host.casefold().strip(".") for host in article_hosts)))
    return tuple(feeds)


def _read_bounded(stream: Any, limit: int) -> bytes:
    chunks: list[bytes] = []
    remaining = limit + 1
    while remaining:
        chunk = stream.read(min(64 * 1024, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection pinned to a previously validated public DNS address."""

    def __init__(self, hostname: str, address: str, timeout: float) -> None:
        super().__init__(hostname, port=443, timeout=timeout)
        self._validated_address = address

    def connect(self) -> None:
        raw = socket.create_connection((self._validated_address, 443), self.timeout)
        self.sock = self._context.wrap_socket(raw, server_hostname=self.host)


def _resolve_public(hostname: str) -> tuple[str, ...]:
    try:
        answers = socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
    except (OSError, socket.gaierror):
        raise NewsRssRequestError(SafeSourceErrorCode.NETWORK_ERROR) from None
    addresses = tuple(dict.fromkeys(answer[4][0] for answer in answers))
    if not addresses:
        raise NewsRssRequestError(SafeSourceErrorCode.NETWORK_ERROR)
    try:
        if any(not ipaddress.ip_address(address).is_global for address in addresses):
            raise NewsRssRequestError(SafeSourceErrorCode.POLICY_BLOCKED)
    except ValueError:
        raise NewsRssRequestError(SafeSourceErrorCode.POLICY_BLOCKED) from None
    return addresses


class NewsRssTransport(Protocol):
    def fetch(self, url: str, timeout: float, max_bytes: int) -> bytes: ...


class SecureNewsRssTransport:
    """Fetch one configured feed over pinned public HTTPS; redirects are rejected."""

    def fetch(self, url: str, timeout: float, max_bytes: int) -> bytes:
        try:
            parsed = validate_https_url(url)
        except ValueError:
            raise NewsRssRequestError(SafeSourceErrorCode.POLICY_BLOCKED) from None
        hostname = parsed.hostname
        addresses = _resolve_public(hostname)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        connection = _PinnedHTTPSConnection(hostname, addresses[0], timeout)
        try:
            connection.request("GET", path, headers={"Host": hostname, "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml", "User-Agent": _USER_AGENT, "Accept-Encoding": "identity"})
            response = connection.getresponse()
            if 300 <= response.status < 400:
                # Redirects are deliberately not followed, so a destination can
                # never bypass the configured allowlist or DNS/IP checks.
                raise NewsRssRequestError(SafeSourceErrorCode.POLICY_BLOCKED)
            if response.status in (401, 403):
                raise NewsRssRequestError(SafeSourceErrorCode.ACCESS_DENIED)
            if response.status == 429:
                raise NewsRssRequestError(SafeSourceErrorCode.RATE_LIMITED)
            if response.status >= 500:
                raise NewsRssRequestError(SafeSourceErrorCode.NETWORK_ERROR)
            if response.status < 200 or response.status >= 300:
                raise NewsRssRequestError(SafeSourceErrorCode.INVALID_FEED)
            body = _read_bounded(response, max_bytes)
        except NewsRssRequestError:
            raise
        except (TimeoutError, socket.timeout):
            raise NewsRssRequestError(SafeSourceErrorCode.TIMEOUT) from None
        except (OSError, http.client.HTTPException):
            raise NewsRssRequestError(SafeSourceErrorCode.NETWORK_ERROR) from None
        finally:
            connection.close()
        if len(body) > max_bytes:
            raise NewsRssRequestError(SafeSourceErrorCode.RESPONSE_TOO_LARGE)
        return body


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].split(":")[-1].casefold()


def _text(element: ElementTree.Element | None) -> str | None:
    if element is None:
        return None
    value = " ".join(part.strip() for part in element.itertext() if part.strip())
    value = html.unescape(_TAG.sub(" ", value)).strip()
    return " ".join(value.split()) or None


def _child(element: ElementTree.Element, name: str) -> ElementTree.Element | None:
    return next((child for child in element if _local_name(child.tag) == name), None)


def _parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        return None


def _parse_xml(payload: bytes) -> ElementTree.Element:
    """Reject DTDs/entities before ElementTree parses the bounded document."""
    parser = expat.ParserCreate()

    def reject_doctype(*_args: Any) -> None:
        raise NewsRssRequestError(SafeSourceErrorCode.INVALID_FEED)

    parser.StartDoctypeDeclHandler = reject_doctype
    parser.ExternalEntityRefHandler = lambda *_args: 0
    try:
        parser.Parse(payload, True)
        return ElementTree.fromstring(payload)
    except NewsRssRequestError:
        raise
    except (expat.ExpatError, ElementTree.ParseError, ValueError):
        raise NewsRssRequestError(SafeSourceErrorCode.INVALID_FEED) from None


def _article_url(entry: ElementTree.Element, feed: NewsRssFeed) -> str | None:
    links = [child for child in entry if _local_name(child.tag) == "link"]
    link_element = next(
        (link for link in links if link.attrib.get("rel", "alternate").casefold() == "alternate"),
        None,
    )
    if link_element is None:
        return None
    raw = link_element.attrib.get("href") or _text(link_element)
    if not raw:
        return None
    try:
        candidate = validate_https_url(raw)
        feed_host = urlsplit(feed.url).hostname
        # Link metadata is retained only for the configured publisher host;
        # article URLs are never fetched by this collector.
        allowed_hosts = {feed_host.casefold(), *feed.article_hosts}
        if candidate.hostname.casefold() not in allowed_hosts:
            return None
        return candidate.geturl()
    except (ValueError, AttributeError):
        return None


def _entry_records(root: ElementTree.Element, feed: NewsRssFeed, retrieved: datetime,
                   terms: tuple[str, ...]) -> tuple[list[NewsRssArticleRecord], tuple[SafeSourceErrorCode, ...]]:
    root_name = _local_name(root.tag)
    if root_name == "rss":
        channel = _child(root, "channel")
        entries = [child for child in (channel if channel is not None else ()) if _local_name(child.tag) == "item"]
        publisher = _text(_child(channel, "title")) if channel is not None else None
        kind = "rss"
    elif root_name == "feed":
        entries = [child for child in root if _local_name(child.tag) == "entry"]
        publisher = _text(_child(root, "title"))
        kind = "atom"
    else:
        raise NewsRssRequestError(SafeSourceErrorCode.INVALID_FEED)
    records: list[NewsRssArticleRecord] = []
    errors: list[SafeSourceErrorCode] = []
    for entry in entries:
        title = _text(_child(entry, "title"))
        summary_element = _child(entry, "description" if kind == "rss" else "summary")
        summary = _text(summary_element)
        text_to_match = " ".join((title or "", summary or "")).casefold()
        if terms and not any(term.casefold() in text_to_match for term in terms):
            continue
        date_value = _text(_child(entry, "pubdate" if kind == "rss" else "updated"))
        if date_value is None and kind == "atom":
            date_value = _text(_child(entry, "published"))
        guid = _text(_child(entry, "guid" if kind == "rss" else "id"))
        if title is None:
            errors.append(SafeSourceErrorCode.CONTENT_UNAVAILABLE)
        if date_value and _parse_date(date_value) is None:
            errors.append(SafeSourceErrorCode.CONTENT_UNAVAILABLE)
        link = _article_url(entry, feed)
        has_article_link = any(
            _local_name(child.tag) == "link"
            and child.attrib.get("rel", "alternate").casefold() == "alternate"
            for child in entry
        )
        if has_article_link and link is None:
            errors.append(SafeSourceErrorCode.POLICY_BLOCKED)
        records.append(NewsRssArticleRecord(
            feed_url=feed.url,
            article_url=link,
            guid=guid,
            publisher=publisher or feed.publisher,
            title=title,
            description=summary,
            published_at=_parse_date(date_value),
            retrieved_at=retrieved,
        ))
    return records, tuple(dict.fromkeys(errors))


def _relevance_terms(config: ConfirmedAnalysisConfiguration) -> tuple[str, ...]:
    values = [config.interpretation.original_query]
    for subject in config.interpretation.subjects:
        values.extend((subject.name, subject.context or "", *subject.aspects))
    tokens: list[str] = []
    for value in values:
        for token in re.findall(r"[\w-]{3,}", value.casefold()):
            if token not in tokens:
                tokens.append(token)
    # Subject phrases are included first and aid exact-title matching.
    phrases = [subject.name for subject in config.interpretation.subjects]
    phrases.extend(subject.context for subject in config.interpretation.subjects if subject.context)
    phrases = [p for p in phrases if p]
    return tuple(phrases + tokens)


class NewsRssCollector:
    """Collect relevant metadata only from feeds explicitly present in catalog."""

    def __init__(self, settings: Settings, transport: NewsRssTransport | None = None) -> None:
        self._settings = settings
        self._transport = transport or SecureNewsRssTransport()

    def collect(self, configuration_snapshot: dict[str, Any]) -> SourceOutcome[NewsRssArticleRecord]:
        try:
            config = ConfirmedAnalysisConfiguration.model_validate(configuration_snapshot)
            feeds = parse_feed_catalog(self._settings.news_rss_feed_catalog)
        except (ValidationError, ValueError, TypeError):
            return self._outcome(SourceOutcomeStatus.FAILED, SafeSourceErrorCode.POLICY_BLOCKED)
        if not feeds:
            return self._outcome(SourceOutcomeStatus.UNAVAILABLE, SafeSourceErrorCode.CONTENT_UNAVAILABLE)

        terms = _relevance_terms(config)
        confirmed_text = " ".join((
            config.interpretation.original_query,
            *(part for subject in config.interpretation.subjects
              for part in (subject.name, subject.context or "", *subject.aspects)),
        )).casefold()
        matched_feeds = [feed for feed in feeds if any(term.casefold() in confirmed_text for term in feed.subject_terms)]
        if not matched_feeds:
            return self._outcome(SourceOutcomeStatus.UNAVAILABLE, SafeSourceErrorCode.NO_MATCHING_FEED)

        retrieved = datetime.now(timezone.utc)
        collected: list[NewsRssArticleRecord] = []
        errors: list[SafeSourceErrorCode] = []
        errors: list[SafeSourceErrorCode] = []
        for feed in matched_feeds:
            try:
                body = self._transport.fetch(
                    feed.url, self._settings.news_rss_http_timeout_seconds,
                    self._settings.news_rss_max_response_bytes,
                )
                if len(body) > self._settings.news_rss_max_response_bytes:
                    raise NewsRssRequestError(SafeSourceErrorCode.RESPONSE_TOO_LARGE)
                root = _parse_xml(body)
                records, feed_errors = _entry_records(root, feed, retrieved, terms)
                collected.extend(records)
                errors.extend(feed_errors)
            except NewsRssRequestError as exc:
                errors.append(exc.code)
            except Exception:
                errors.append(SafeSourceErrorCode.UNKNOWN_SOURCE_ERROR)

        unique: list[NewsRssArticleRecord] = []
        seen: set[tuple[str, str]] = set()
        for record in collected:
            identity = ("guid", record.guid.casefold()) if record.guid else (
                ("url", record.article_url.casefold()) if record.article_url else
                ("title", (record.title or "").casefold())
            )
            if identity in seen:
                continue
            seen.add(identity)
            unique.append(record)

        error_codes = tuple(dict.fromkeys(errors))
        if error_codes and unique:
            status = SourceOutcomeStatus.PARTIAL
        elif error_codes and not unique:
            status = SourceOutcomeStatus.FAILED
        else:
            status = SourceOutcomeStatus.SUCCESS
        return SourceOutcome(CollectionSource.NEWS_RSS, status, tuple(unique), error_codes)

    @staticmethod
    def _outcome(status: SourceOutcomeStatus, code: SafeSourceErrorCode) -> SourceOutcome[NewsRssArticleRecord]:
        return SourceOutcome(CollectionSource.NEWS_RSS, status, (), (code,))
