"""Narrow request allowlist for public YouTube Data API reads using an API key."""

from __future__ import annotations

import re


_VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class YouTubePublicDataPolicy:
    """Allow only public list requests; callers must separately opt in.

    This policy covers collection only. It does not authorize analysis, private
    resources, moderation data, or writes. Public comments are restricted to
    published threads for video IDs obtained through public video search.
    """

    @classmethod
    def require_request(
        cls,
        endpoint: str,
        params: dict[str, str],
        *,
        known_public_video_ids=(),
    ) -> None:
        if not isinstance(params, dict) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in params.items()
        ):
            raise PermissionError("youtube_public_request_denied")

        if endpoint == "search":
            cls._require_search(params)
        elif endpoint == "videos":
            cls._require_video_metadata(params)
        elif endpoint == "commentThreads":
            cls._require_published_comments(params, set(known_public_video_ids))
        else:
            raise PermissionError("youtube_public_request_denied")

    @staticmethod
    def _require_search(params: dict[str, str]) -> None:
        if (
            set(params) != {"part", "type", "maxResults", "order", "q"}
            or params["part"] != "snippet"
            or params["type"] != "video"
            or params["order"] not in {"relevance", "date", "viewCount", "rating", "title"}
            or not params["q"].strip()
        ):
            raise PermissionError("youtube_public_request_denied")
        YouTubePublicDataPolicy._require_integer(params["maxResults"], 1, 50)

    @staticmethod
    def _require_video_metadata(params: dict[str, str]) -> None:
        if set(params) != {"part", "id"}:
            raise PermissionError("youtube_public_request_denied")
        parts = set(params["part"].split(","))
        if not parts or not parts <= {"snippet", "statistics"} or "snippet" not in parts:
            raise PermissionError("youtube_public_request_denied")
        ids = params["id"].split(",")
        if not 1 <= len(ids) <= 50 or any(not _VIDEO_ID.fullmatch(value) for value in ids):
            raise PermissionError("youtube_public_request_denied")

    @staticmethod
    def _require_published_comments(
        params: dict[str, str], known_public_video_ids: set[str]
    ) -> None:
        required = {"part", "videoId", "maxResults", "textFormat", "moderationStatus"}
        if set(params) not in (required, required | {"pageToken"}):
            raise PermissionError("youtube_public_request_denied")
        if (
            params["part"] != "snippet"
            or params["textFormat"] != "plainText"
            or params["moderationStatus"] != "published"
            or params["videoId"] not in known_public_video_ids
        ):
            raise PermissionError("youtube_public_request_denied")
        YouTubePublicDataPolicy._require_integer(params["maxResults"], 1, 100)
        if "pageToken" in params and not params["pageToken"].strip():
            raise PermissionError("youtube_public_request_denied")

    @staticmethod
    def _require_integer(value: str, minimum: int, maximum: int) -> None:
        try:
            number = int(value)
        except (TypeError, ValueError, OverflowError):
            raise PermissionError("youtube_public_request_denied") from None
        if not minimum <= number <= maximum:
            raise PermissionError("youtube_public_request_denied")
