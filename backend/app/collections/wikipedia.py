"""Optional Wikipedia background-context provider (never an opinion source)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from turtle import title
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from pydantic import ValidationError

from app.collections.contracts import (
    CollectionSource,
    SafeSourceErrorCode,
    SourceOutcome,
    SourceOutcomeStatus,
    WikipediaContextRecord,
)
from app.collections.preprocessing import clean_text, normalize_timestamp, relevance_for_subjects
from app.core.config import Settings
from app.schemas.analyses import ConfirmedAnalysisConfiguration

API_URL = "https://en.wikipedia.org/w/api.php"
USER_AGENT = "RealityLens/0.1 (optional background context provider)"


class WikipediaRequestError(Exception):
    def __init__(self, code: SafeSourceErrorCode) -> None:
        self.code = code
        super().__init__(code.value)


class WikipediaTransport(Protocol):
    def get_json(self, params: dict[str, str], timeout: float, max_bytes: int) -> dict[str, Any]: ...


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


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, _req, _fp, _code, _msg, _headers, _newurl):
        return None


class SecureWikipediaTransport:
    """Fixed-host HTTPS API transport with bounded bodies and redirects denied."""

    def get_json(self, params: dict[str, str], timeout: float, max_bytes: int) -> dict[str, Any]:
        request_url = f"{API_URL}?{urlencode(params)}"
        if len(request_url) > 16_384:
            raise WikipediaRequestError(SafeSourceErrorCode.POLICY_BLOCKED)
        request = Request(
            request_url,
            headers={"Accept": "application/json", "User-Agent": USER_AGENT, "Accept-Encoding": "identity"},
        )
        opener = build_opener(_NoRedirect())
        try:
            with opener.open(request, timeout=timeout) as response:
                body = _read_bounded(response, max_bytes)
        except HTTPError as exc:
            if 300 <= exc.code < 400:
                raise WikipediaRequestError(SafeSourceErrorCode.POLICY_BLOCKED) from None
            if exc.code == 429:
                raise WikipediaRequestError(SafeSourceErrorCode.RATE_LIMITED) from None
            if exc.code >= 500:
                raise WikipediaRequestError(SafeSourceErrorCode.NETWORK_ERROR) from None
            raise WikipediaRequestError(SafeSourceErrorCode.INVALID_RESPONSE) from None
        except TimeoutError:
            raise WikipediaRequestError(SafeSourceErrorCode.TIMEOUT) from None
        except URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise WikipediaRequestError(SafeSourceErrorCode.TIMEOUT) from None
            raise WikipediaRequestError(SafeSourceErrorCode.NETWORK_ERROR) from None
        except OSError:
            raise WikipediaRequestError(SafeSourceErrorCode.NETWORK_ERROR) from None
        if len(body) > max_bytes:
            raise WikipediaRequestError(SafeSourceErrorCode.RESPONSE_TOO_LARGE)
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            raise WikipediaRequestError(SafeSourceErrorCode.INVALID_RESPONSE) from None
        if not isinstance(payload, dict):
            raise WikipediaRequestError(SafeSourceErrorCode.INVALID_RESPONSE)
        return payload


def _license_url(payload: dict[str, Any]) -> str | None:
    query = payload.get("query")
    rights = query.get("rightsinfo") if isinstance(query, dict) else None
    value = rights.get("url") if isinstance(rights, dict) else None
    if not isinstance(value, str) or not value.startswith("https://"):
        return None
    return value


def _pages(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [page for page in value if isinstance(page, dict)]
    if isinstance(value, dict):
        return [page for page in value.values() if isinstance(page, dict)]
    return []


class WikipediaContextProvider:
    """Fetch a small, attributed Wikipedia context sample when explicitly selected."""

    def __init__(self, settings: Settings, transport: WikipediaTransport | None = None) -> None:
        self._settings = settings
        self._transport = transport or SecureWikipediaTransport()

    def collect(self, configuration_snapshot: dict[str, Any]) -> SourceOutcome[WikipediaContextRecord]:
        try:
            config = ConfirmedAnalysisConfiguration.model_validate(configuration_snapshot)
        except (ValidationError, ValueError, TypeError):
            return self._outcome(SourceOutcomeStatus.FAILED, SafeSourceErrorCode.POLICY_BLOCKED)
        if not config.sources.wikipedia_background_context:
            return self._outcome(SourceOutcomeStatus.UNAVAILABLE, SafeSourceErrorCode.POLICY_BLOCKED)

        query = " ".join((config.interpretation.original_query, *(subject.name for subject in config.interpretation.subjects)))
        params = {
            "action": "query",
            "generator": "search",
            "gsrsearch": query,
            "gsrlimit": str(self._settings.wikipedia_max_context_pages),
            "prop": "extracts|info|revisions",
            "inprop": "url",
            "rvprop": "ids|timestamp",
            "rvlimit": "1",
            "explaintext": "1",
            "exchars": str(self._settings.wikipedia_max_context_chars_per_page),
            "meta": "siteinfo",
            "siprop": "rightsinfo",
            "format": "json",
            "formatversion": "2",
        }
        try:
            response = self._transport.get_json(
                params, self._settings.wikipedia_http_timeout_seconds,
                self._settings.wikipedia_max_response_bytes,
            )
        except WikipediaRequestError as exc:
            return self._outcome(SourceOutcomeStatus.FAILED, exc.code)
        except Exception:
            return self._outcome(SourceOutcomeStatus.FAILED, SafeSourceErrorCode.UNKNOWN_SOURCE_ERROR)

        query_response = response.get("query")
        raw_pages = query_response.get("pages") if isinstance(query_response, dict) else None
        if raw_pages is None:
            return self._outcome(SourceOutcomeStatus.FAILED, SafeSourceErrorCode.INVALID_RESPONSE)
        license_url = _license_url(response)
        retrieved_at = datetime.now(timezone.utc)
        records: list[WikipediaContextRecord] = []
        incomplete = license_url is None
        for page in _pages(raw_pages):
            title = page.get("title")
            text = clean_text(page.get("extract") if isinstance(page.get("extract"), str) else None)
            text = text[: self._settings.wikipedia_max_context_chars_per_page]
            if not isinstance(title, str) or not title.strip() or not text:
                incomplete = True
                continue
            if not relevance_for_subjects(" ".join((title, text)), config.interpretation.subjects):
                continue
            revisions = page.get("revisions")
            revision = revisions[0] if isinstance(revisions, list) and revisions and isinstance(revisions[0], dict) else {}
            revision_id = revision.get("revid")
            if not isinstance(revision_id, int) or revision_id < 0:
                revision_id = None
                incomplete = True
            revision_at = normalize_timestamp(revision.get("timestamp"))
            if revision.get("timestamp") is not None and revision_at is None:
                incomplete = True
            # Build the URL from a fixed origin and returned title; never trust
            # an API-provided URL to change the request destination.
            safe_chars = "()!$&'*,;=:@-._~"
            encoded_title = quote(title.replace(" ", "_"), safe=safe_chars)
            page_url = f"https://en.wikipedia.org/wiki/{encoded_title}"
            records.append(WikipediaContextRecord(
                page_title=title,
                page_url=page_url,
                revision_id=revision_id,
                revision_at=revision_at,
                text=text,
                license_url=license_url,
                retrieved_at=retrieved_at,
            ))
        status = SourceOutcomeStatus.PARTIAL if incomplete and records else (
            SourceOutcomeStatus.FAILED if incomplete and not records else SourceOutcomeStatus.SUCCESS
        )
        errors = (SafeSourceErrorCode.CONTENT_UNAVAILABLE,) if incomplete else ()
        return SourceOutcome(CollectionSource.WIKIPEDIA, status, tuple(records), errors)

    @staticmethod
    def _outcome(status: SourceOutcomeStatus, code: SafeSourceErrorCode) -> SourceOutcome[WikipediaContextRecord]:
        return SourceOutcome(CollectionSource.WIKIPEDIA, status, (), (code,))
