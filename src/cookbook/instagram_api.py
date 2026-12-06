"""Read a professional Instagram profile through Meta's Graph API (Business Discovery).

The client only reads. It sends the token only in the ``Authorization`` header, calls
only the allow-listed paths, and turns responses into plain dataclasses. Its
exceptions carry a fixed text from ``REASONS`` plus integers, never a token, a
username or Meta's own message.
"""

from __future__ import annotations

import http.client
import json
import re
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import Message
from typing import IO, Any
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .import_reasons import REASONS

GRAPH_ROOT = "https://graph.facebook.com/v27.0/"
PAGE_SIZE = 50
MEDIA_FIELDS = (
    "id,caption,permalink,timestamp,media_type,media_product_type,media_url,thumbnail_url,"
    "children{media_type,media_url}"
)
_ACCOUNTS_PATH = "me/assigned_instagram_accounts"
_TIMEOUT = 30.0
_RETRY_DELAYS = (10, 30, 90)
_MAX_RATE_WAITS = 3
_DEFAULT_RATE_WAIT = 3600
_MIN_RATE_WAIT = 60
_MAX_RATE_WAIT = 3600
_RATE_LIMIT_CODES = frozenset({4, 17, 32, 613, *range(80001, 80015)})
_TRANSIENT_CODES = frozenset({1, 2})

_ACCOUNT_ID_RE = re.compile(r"[0-9]{1,32}")
_USERNAME_RE = re.compile(r"[A-Za-z0-9._]{1,30}")
_CURSOR_RE = re.compile(r"[A-Za-z0-9_=+/.-]{1,2048}")
_TOKEN_RE = re.compile(r"[!-~]+")
_SHORTCODE_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_PERMALINK_RE = re.compile(
    r"https://www\.instagram\.com/(?:[A-Za-z0-9._]{1,30}/)?(p|reel|tv)/([A-Za-z0-9_-]{1,64})/?"
)

Transport = Callable[[str, Mapping[str, str], float], tuple[int, Mapping[str, str], bytes]]


class InstagramApiError(Exception):
    """A stopped API call. ``str()`` is the fixed English text for ``reason``."""

    def __init__(
        self,
        reason: str,
        http_status: int | None = None,
        code: int | None = None,
        subcode: int | None = None,
    ) -> None:
        super().__init__(REASONS[reason])
        self.reason = reason
        self.http_status = http_status
        self.code = code
        self.subcode = subcode

    def diagnostic(self) -> str:
        """Numbers and a reason code only; safe to log."""

        return (
            f"reason={self.reason} http={self.http_status or 0} "
            f"code={self.code or 0} subcode={self.subcode or 0}"
        )


@dataclass(frozen=True)
class MediaItem:
    """One post, already mapped onto the cookbook's fields."""

    shortcode: str
    segment: str
    timestamp_utc: str
    caption: str
    media_type: str
    is_video: bool
    picture_url: str


@dataclass(frozen=True)
class ProfilePage:
    """One page of a profile's media, newest first."""

    username: str
    name: str
    total: int
    items: tuple[MediaItem, ...]
    skipped: int


class _RefuseRedirects(HTTPRedirectHandler):
    """Stop at a 3xx. urllib would otherwise resend the Authorization header to the target."""

    def redirect_request(
        self, req: Request, fp: IO[bytes], code: int, msg: str, headers: Message, newurl: str
    ) -> None:
        return None


_OPENER = build_opener(_RefuseRedirects)


def _default_transport(
    url: str, headers: Mapping[str, str], timeout: float
) -> tuple[int, Mapping[str, str], bytes]:
    """Send one GET with urllib. Error responses are returned, not raised; redirects are not followed."""

    request = Request(url, headers=dict(headers), method="GET")
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            return response.status, dict(response.headers), response.read()
    except HTTPError as error:
        return error.code, dict(error.headers), error.read()


def _int_or_none(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _reason_for_code(code: int | None) -> str:
    if code in (190, 102):
        return "token_invalid"
    if code == 110:
        return "profile_unavailable"
    if code == 10 or (code is not None and 200 <= code <= 299):
        return "permission_missing"
    if code in _RATE_LIMIT_CODES:
        return "rate_limited"
    if code in _TRANSIENT_CODES:
        return "unavailable"
    return "api_error"


def _decode(status: int, body: bytes) -> dict[str, Any]:
    """Return the JSON object of a successful response, or raise the matching error."""

    if status >= 500:
        raise InstagramApiError("unavailable", http_status=status)
    if status == 401:
        raise InstagramApiError("token_invalid", http_status=status)
    if status == 429:
        raise InstagramApiError("rate_limited", http_status=status)
    if 300 <= status < 400:
        # Redirects are refused (see _default_transport), so a 3xx is never a success.
        raise InstagramApiError("api_error", http_status=status)
    try:
        payload = json.loads(body)
    except ValueError:
        raise InstagramApiError("api_error", http_status=status) from None
    if not isinstance(payload, dict):
        raise InstagramApiError("api_error", http_status=status)
    error = payload.get("error")
    if isinstance(error, dict):
        code = _int_or_none(error.get("code"))
        subcode = _int_or_none(error.get("error_subcode"))
        raise InstagramApiError(
            _reason_for_code(code), http_status=status, code=code, subcode=subcode
        )
    if status >= 400:
        raise InstagramApiError("api_error", http_status=status)
    return payload


def _header(headers: Mapping[str, str], name: str) -> str | None:
    """A response header by its lower-case name; HTTP header names are case-insensitive."""

    lowered = {key.lower(): value for key, value in headers.items()}
    return lowered.get(name)


def _json_header(headers: Mapping[str, str], name: str) -> object:
    """The decoded JSON of a header, or ``None`` when it is absent or not JSON."""

    raw = _header(headers, name)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        return None


def _or_dash(value: int | None) -> str:
    return "-" if value is None else str(value)


_USAGE_MAX = 100_000


@dataclass(frozen=True)
class Usage:
    """Meta's usage percentages from one header. ``None`` means absent or invalid."""

    call_count: int | None = None
    total_cputime: int | None = None
    total_time: int | None = None

    def text(self) -> str:
        """``a/b/c``, with ``-`` for an absent number. Holds integers only."""

        return "/".join(_or_dash(value) for value in (self.call_count, self.total_cputime, self.total_time))


def _usage_percent(value: object) -> int | None:
    number = _int_or_none(value)
    return number if number is not None and 0 <= number <= _USAGE_MAX else None


def _usage_from(entry: object) -> Usage | None:
    if not isinstance(entry, dict):
        return None
    return Usage(
        call_count=_usage_percent(entry.get("call_count")),
        total_cputime=_usage_percent(entry.get("total_cputime")),
        total_time=_usage_percent(entry.get("total_time")),
    )


def _app_usage(headers: Mapping[str, str]) -> Usage | None:
    """The ``x-app-usage`` header: one object of percentages for the app."""

    return _usage_from(_json_header(headers, "x-app-usage"))


def _buc_usage(headers: Mapping[str, str]) -> Usage | None:
    """The first entry of the first id in ``x-business-use-case-usage``. The id is never kept."""

    usage = _json_header(headers, "x-business-use-case-usage")
    if not isinstance(usage, dict):
        return None
    entries = next(iter(usage.values()), None)
    return _usage_from(entries[0]) if isinstance(entries, list) and entries else None


def _usage_minutes(headers: Mapping[str, str]) -> int | None:
    """The largest ``estimated_time_to_regain_access`` (minutes) in the usage header."""

    usage = _json_header(headers, "x-business-use-case-usage")
    if usage is None:
        return None

    found: list[int] = []

    def walk(node: object) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "estimated_time_to_regain_access" and _int_or_none(value) is not None:
                    found.append(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(usage)
    return max(found, default=None)


def _rate_wait_seconds(headers: Mapping[str, str]) -> int:
    minutes = _usage_minutes(headers)
    if minutes is None or minutes <= 0:
        return _DEFAULT_RATE_WAIT
    return min(_MAX_RATE_WAIT, max(_MIN_RATE_WAIT, minutes * 60))


def _parse_timestamp(value: object) -> str | None:
    """Meta's ``+0000`` timestamp as the UTC ISO string the rows store."""

    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        return None
    return parsed.astimezone(UTC).isoformat()


def _picture_url(raw: dict[str, Any], media_type: str) -> str:
    """Photo for the card: a video uses its thumbnail, never the video file."""

    candidates: list[object] = []
    if media_type == "VIDEO":
        candidates.append(raw.get("thumbnail_url"))
    elif media_type == "CAROUSEL_ALBUM":
        children = raw.get("children")
        data = children.get("data") if isinstance(children, dict) else None
        for child in data if isinstance(data, list) else []:
            if isinstance(child, dict) and child.get("media_type") == "IMAGE":
                candidates.append(child.get("media_url"))
                break
        candidates.append(raw.get("media_url"))
    else:
        candidates.append(raw.get("media_url"))
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.startswith("https://"):
            return candidate
    return ""


def _media_item(raw: object) -> MediaItem | None:
    """Map one media object, or ``None`` when its permalink or timestamp is unusable."""

    if not isinstance(raw, dict):
        return None
    permalink = raw.get("permalink")
    match = _PERMALINK_RE.fullmatch(permalink) if isinstance(permalink, str) else None
    timestamp = _parse_timestamp(raw.get("timestamp"))
    if match is None or timestamp is None:
        return None
    media_type = raw.get("media_type") if isinstance(raw.get("media_type"), str) else ""
    caption = raw.get("caption") if isinstance(raw.get("caption"), str) else ""
    return MediaItem(
        shortcode=match[2],
        segment=match[1],
        timestamp_utc=timestamp,
        caption=caption,
        media_type=media_type,
        is_video=media_type == "VIDEO",
        picture_url=_picture_url(raw, media_type),
    )


class GraphClient:
    """Read-only client for the configured account's Business Discovery data."""

    def __init__(
        self,
        token: str,
        *,
        transport: Transport | None = None,
        sleep: Callable[[float], None] | None = None,
        on_wait: Callable[[int], None] | None = None,
        patient: bool = True,
        report: Callable[[str], None] | None = None,
    ) -> None:
        """``patient=False`` fails fast: no sleeps, so rate limits and outages stop at once.

        ``on_wait(seconds)`` is called when a wait starts and with 0 when it ends. ``report``
        gets the numbers-only "waiting" line when a wait starts.
        """

        self._token = token
        self._transport: Transport = transport or _default_transport
        self._sleep = sleep if sleep is not None else time.sleep
        self._on_wait = on_wait or (lambda seconds: None)
        self._report = report or (lambda line: None)
        self._patient = patient
        self._requests = 0
        self._app_usage = Usage()
        self._buc_usage = Usage()

    def __repr__(self) -> str:
        return "GraphClient(token=<hidden>)"

    @property
    def requests(self) -> int:
        """Requests sent, retries included."""

        return self._requests

    @property
    def app_usage(self) -> Usage:
        """The latest app usage. A response without a usable header keeps the earlier numbers."""

        return self._app_usage

    @property
    def buc_usage(self) -> Usage:
        """The latest business-use-case usage, with the same rule as ``app_usage``."""

        return self._buc_usage

    def usage_line(self) -> str:
        """The closing line for a run: request count and usage, numbers only."""

        return (
            f"Instagram API usage: requests={self._requests} "
            f"app_usage={self._app_usage.text()} buc_usage={self._buc_usage.text()}"
        )

    def _remember_usage(self, headers: Mapping[str, str]) -> None:
        app = _app_usage(headers)
        if app is not None:
            self._app_usage = app
        buc = _buc_usage(headers)
        if buc is not None:
            self._buc_usage = buc

    def _waiting_line(self, failure: InstagramApiError, seconds: int) -> str:
        return (
            f"Instagram API waiting: http={_or_dash(failure.http_status)} code={_or_dash(failure.code)} "
            f"subcode={_or_dash(failure.subcode)} wait={seconds} requests={self._requests} "
            f"app_usage={self._app_usage.text()} buc_usage={self._buc_usage.text()}"
        )

    def _get(self, path: str, fields: str) -> dict[str, Any]:
        """GET one allow-listed path. Retries transient failures and waits out rate limits."""

        if path != _ACCOUNTS_PATH and not _ACCOUNT_ID_RE.fullmatch(path):
            raise InstagramApiError("api_error")
        if not self._token:
            raise InstagramApiError("token_missing")
        if not _TOKEN_RE.fullmatch(self._token):
            raise InstagramApiError("token_invalid")

        url = f"{GRAPH_ROOT}{path}?{urlencode({'fields': fields})}"
        headers = {"Authorization": f"Bearer {self._token}"}
        rate_waits = 0
        retries = 0
        while True:
            response_headers: Mapping[str, str] = {}
            self._requests += 1
            try:
                status, response_headers, body = self._transport(url, headers, _TIMEOUT)
            except (OSError, http.client.HTTPException):
                # Raised outside this except block, so the error is not chained to the cause.
                failure = InstagramApiError("unavailable")
            else:
                self._remember_usage(response_headers)
                try:
                    return _decode(status, body)
                except InstagramApiError as error:
                    failure = error

            if failure.reason == "unavailable" and self._patient and retries < len(_RETRY_DELAYS):
                self._sleep(_RETRY_DELAYS[retries])
                retries += 1
                continue
            if failure.reason == "rate_limited" and self._patient and rate_waits < _MAX_RATE_WAITS:
                seconds = _rate_wait_seconds(response_headers)
                self._report(self._waiting_line(failure, seconds))
                self._on_wait(seconds)
                self._sleep(seconds)
                self._on_wait(0)
                rate_waits += 1
                continue
            raise failure

    def own_account_id(self) -> str:
        """The Instagram account id the token is assigned to."""

        payload = self._get(_ACCOUNTS_PATH, "id")
        data = payload.get("data")
        if not isinstance(data, list):
            raise InstagramApiError("api_error")
        if not data:
            raise InstagramApiError("no_account")
        first = data[0]
        account_id = first.get("id") if isinstance(first, dict) else None
        if not isinstance(account_id, str) or not _ACCOUNT_ID_RE.fullmatch(account_id):
            raise InstagramApiError("api_error")
        return account_id

    def profile_pages(self, account_id: str, username: str) -> Iterator[ProfilePage]:
        """Yield the profile's media page by page, newest first, until the last page."""

        if not _USERNAME_RE.fullmatch(username):
            raise InstagramApiError("profile_unavailable")

        cursor: str | None = None
        seen_cursors: set[str] = set()
        pages = 0
        while True:
            media = f"media.limit({PAGE_SIZE})"
            if cursor is not None:
                media += f".after({cursor})"
            fields = (
                f"business_discovery.username({username})"
                "{username,name,media_count,"
                f"{media}{{{MEDIA_FIELDS}}}"
                "}"
            )
            payload = self._get(account_id, fields)
            discovery = payload.get("business_discovery")
            if not isinstance(discovery, dict):
                raise InstagramApiError("profile_unavailable")

            total = _int_or_none(discovery.get("media_count")) or 0
            media_block = discovery.get("media")
            data = media_block.get("data") if isinstance(media_block, dict) else None
            if data is not None and not isinstance(data, list):
                raise InstagramApiError("api_error")
            items: list[MediaItem] = []
            skipped = 0
            for raw in data or []:
                item = _media_item(raw)
                if item is None:
                    skipped += 1
                else:
                    items.append(item)
            pages += 1
            if pages > total // PAGE_SIZE + 10:
                raise InstagramApiError("paging_stalled")
            name = discovery.get("name")
            page_username = discovery.get("username")
            yield ProfilePage(
                username=page_username if isinstance(page_username, str) else username,
                name=name if isinstance(name, str) else "",
                total=total,
                items=tuple(items),
                skipped=skipped,
            )

            if not data:
                return
            paging = media_block.get("paging") if isinstance(media_block, dict) else None
            cursors = paging.get("cursors") if isinstance(paging, dict) else None
            after = cursors.get("after") if isinstance(cursors, dict) else None
            if after is None:
                return
            if not isinstance(after, str) or not _CURSOR_RE.fullmatch(after) or after in seen_cursors:
                raise InstagramApiError("paging_stalled")
            seen_cursors.add(after)
            cursor = after
