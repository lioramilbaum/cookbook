"""A fake Graph API transport with synthetic data only. Nothing here touches the network."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

# Obvious sentinels: never a real token, username or caption.
TOKEN = "TOKEN-SENTINEL-do-not-log"
USERNAME = "example_profile"
NAME = "Example Profile"
ACCOUNT_ID = "17840000000000001"
PAGE = 50

Response = tuple[int, Mapping[str, str], bytes]


def make_item(number: int, *, segment: str = "p", media_type: str = "IMAGE", **overrides: object) -> dict[str, Any]:
    """A synthetic media object. A ``None`` override removes that field."""

    shortcode = f"Sc{number:04d}"
    item: dict[str, Any] = {
        "id": f"1784{number:012d}",
        "caption": f"Synthetic caption {number}",
        "permalink": f"https://www.instagram.com/{segment}/{shortcode}/",
        "timestamp": f"2026-12-03T06:{number % 60:02d}:43+0000",
        "media_type": media_type,
        "media_product_type": "FEED",
        "media_url": f"https://cdn.example/{shortcode}.jpg",
    }
    for key, value in overrides.items():
        if value is None:
            item.pop(key, None)
        else:
            item[key] = value
    return item


def make_video(number: int, **overrides: object) -> dict[str, Any]:
    """A synthetic reel: the video file in ``media_url`` and its cover in ``thumbnail_url``."""

    shortcode = f"Sc{number:04d}"
    values: dict[str, object] = {
        "media_url": f"https://cdn.example/{shortcode}.mp4",
        "thumbnail_url": f"https://cdn.example/{shortcode}-cover.jpg",
    }
    values.update(overrides)
    return make_item(number, segment="reel", media_type="VIDEO", **values)


def json_response(payload: object, status: int = 200, headers: Mapping[str, str] | None = None) -> Response:
    return status, dict(headers or {}), json.dumps(payload).encode("utf-8")


def error_body(code: int, message: str = "Synthetic error", subcode: int | None = None) -> dict[str, Any]:
    error: dict[str, Any] = {"message": message, "type": "OAuthException", "code": code}
    if subcode is not None:
        error["error_subcode"] = subcode
    return {"error": error}


def fields_of(url: str) -> str:
    """The decoded ``fields`` query value of a recorded request."""

    return parse_qs(urlsplit(url).query)["fields"][0]


class FakeGraph:
    """Serves the verified response shapes for ``media`` (newest first) and records requests.

    ``plan(response, when=...)`` queues a response (or an exception) for the next request
    whose URL contains ``when``; planned responses are used before the normal ones.
    """

    def __init__(
        self,
        media: list[dict[str, Any]],
        *,
        accounts: list[dict[str, Any]] | None = None,
        username: str = USERNAME,
        name: str = NAME,
    ) -> None:
        self.media = media
        self.accounts = [{"id": ACCOUNT_ID}] if accounts is None else accounts
        self.username = username
        self.name = name
        self.requests: list[tuple[str, dict[str, str]]] = []
        self._planned: list[tuple[str, Response | BaseException]] = []

    def plan(self, response: Response | BaseException, when: str = "") -> None:
        self._planned.append((when, response))

    def urls(self) -> list[str]:
        return [url for url, _ in self.requests]

    def __call__(self, url: str, headers: Mapping[str, str], timeout: float) -> Response:
        self.requests.append((url, dict(headers)))
        for index, (when, response) in enumerate(self._planned):
            if when in unquote(url):
                del self._planned[index]
                if isinstance(response, BaseException):
                    raise response
                return response
        path = urlsplit(url).path
        if path.endswith("/me/assigned_instagram_accounts"):
            return json_response({"data": self.accounts})
        return self._profile(fields_of(url))

    def _profile(self, fields: str) -> Response:
        match = re.search(r"\.after\((C\d+)\)", fields)
        page_index = int(match[1][1:]) if match else 0
        start = page_index * PAGE
        chunk = self.media[start:start + PAGE]
        media: dict[str, Any] = {"data": chunk}
        if start + PAGE < len(self.media):
            media["paging"] = {"cursors": {"before": "B", "after": f"C{page_index + 1}"}}
        return json_response({
            "business_discovery": {
                "username": self.username,
                "name": self.name,
                "media_count": len(self.media),
                "media": media,
            },
            "id": ACCOUNT_ID,
        })


def page_transport(page_factory: Callable[[int], Response]) -> Callable[[str, Mapping[str, str], float], Response]:
    """A transport whose profile responses come from ``page_factory(call_number)``."""

    calls = {"count": 0}

    def transport(url: str, headers: Mapping[str, str], timeout: float) -> Response:
        if urlsplit(url).path.endswith("/me/assigned_instagram_accounts"):
            return json_response({"data": [{"id": ACCOUNT_ID}]})
        calls["count"] += 1
        return page_factory(calls["count"])

    return transport
