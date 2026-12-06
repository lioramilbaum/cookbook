"""The Graph API client: pages, allow-listed calls, error mapping, waits and retries."""

from __future__ import annotations

import http.client
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.error import URLError

import pytest
from instagram_fakes import (
    ACCOUNT_ID,
    TOKEN,
    USERNAME,
    FakeGraph,
    error_body,
    fields_of,
    json_response,
    make_item,
    page_transport,
)

from cookbook.instagram_api import (
    GraphClient,
    InstagramApiError,
    _app_usage,
    _buc_usage,
    _default_transport,
)


def _client(transport, **kwargs) -> GraphClient:
    sleeps: list[float] = []
    kwargs.setdefault("sleep", sleeps.append)
    return GraphClient(TOKEN, transport=transport, **kwargs)


def _all_pages(client: GraphClient, username: str = USERNAME):
    return list(client.profile_pages(client.own_account_id(), username))


def test_pages_are_followed_to_the_end_with_after_cursors() -> None:
    graph = FakeGraph([make_item(n) for n in range(1, 108)])
    pages = _all_pages(_client(graph))

    assert [len(page.items) for page in pages] == [50, 50, 7]
    assert pages[0].total == 107
    fields = [fields_of(url) for url in graph.urls() if "/" + ACCOUNT_ID in url]
    assert "media.limit(50)" in fields[0] and ".after(" not in fields[0]
    assert "media.limit(50).after(C1)" in fields[1]
    assert "media.limit(50).after(C2)" in fields[2]


def test_token_is_only_in_the_authorization_header() -> None:
    graph = FakeGraph([make_item(1)])
    client = _client(graph)
    _all_pages(client)

    assert graph.requests, "the fake transport must have been called"
    for url, headers in graph.requests:
        assert TOKEN not in url
        assert headers == {"Authorization": f"Bearer {TOKEN}"}
    assert TOKEN not in repr(client)


def test_only_allow_listed_get_calls_reach_the_transport() -> None:
    graph = FakeGraph([make_item(1)])
    client = _client(graph)

    with pytest.raises(InstagramApiError) as caught:
        client._get("me/conversations", "id")
    assert caught.value.reason == "api_error"
    assert graph.requests == []

    _all_pages(client)
    assert all("message" not in url and "conversation" not in url for url in graph.urls())
    assert not hasattr(GraphClient, "post")


def test_illegal_username_is_rejected_before_any_request() -> None:
    graph = FakeGraph([make_item(1)])
    with pytest.raises(InstagramApiError) as caught:
        _all_pages(_client(graph), username="bad user!")
    assert caught.value.reason == "profile_unavailable"
    assert all("bad" not in url for url in graph.urls())


def test_illegal_cursor_is_rejected() -> None:
    def page(call: int):
        return json_response({
            "business_discovery": {
                "username": USERNAME, "name": "", "media_count": 60,
                "media": {"data": [make_item(1)], "paging": {"cursors": {"after": "not valid!"}}},
            },
        })

    with pytest.raises(InstagramApiError) as caught:
        _all_pages(_client(page_transport(page)))
    assert caught.value.reason == "paging_stalled"


_PERMISSION_BODY = {
    "error": {
        "message": "(#10) Application does not have permission for this action",
        "type": "OAuthException",
        "code": 10,
    }
}


@pytest.mark.parametrize(
    ("accounts", "profile", "reason"),
    [
        ((400, error_body(190)), None, "token_invalid"),
        ((401, {}), None, "token_invalid"),
        ((400, _PERMISSION_BODY), None, "permission_missing"),
        ((400, error_body(100, "Unknown field")), None, "api_error"),
        (None, (400, error_body(110, "Invalid user")), "profile_unavailable"),
        (None, (200, {"id": ACCOUNT_ID}), "profile_unavailable"),
        ((200, {"data": []}), None, "no_account"),
        ((200, "unparseable"), None, "api_error"),
    ],
)
def test_error_responses_map_to_fixed_reasons(accounts, profile, reason) -> None:
    def transport(url, headers, timeout):
        if "assigned_instagram_accounts" in url:
            if accounts is None:
                return json_response({"data": [{"id": ACCOUNT_ID}]})
            status, body = accounts
        else:
            status, body = profile
        if isinstance(body, str):
            return status, {}, body.encode("utf-8")
        return json_response(body, status)

    with pytest.raises(InstagramApiError) as caught:
        _all_pages(_client(transport))
    assert caught.value.reason == reason


def test_secrets_never_appear_in_messages_reprs_or_diagnostics() -> None:
    meta_message = f"Invalid token {TOKEN} for {USERNAME}"
    graph = FakeGraph([make_item(1)])
    graph.plan(json_response(error_body(100, meta_message), 400), when="business_discovery")
    client = _client(graph)

    with pytest.raises(InstagramApiError) as caught:
        _all_pages(client)
    error = caught.value
    for text in (str(error), repr(error), error.diagnostic(), repr(client)):
        assert TOKEN not in text
        assert USERNAME not in text
        assert "Invalid token" not in text
    assert error.diagnostic().startswith("reason=api_error http=400 code=100")


def test_rate_limit_waits_an_hour_then_retries_the_same_cursor_without_duplicates() -> None:
    media = [make_item(n) for n in range(1, 61)]
    graph = FakeGraph(media)
    sleeps: list[float] = []
    waits: list[int] = []
    client = GraphClient(TOKEN, transport=graph, sleep=sleeps.append, on_wait=waits.append)
    account_id = client.own_account_id()
    graph.plan(json_response(error_body(4), 400), when="after(C1)")

    shortcodes = [item.shortcode for page in client.profile_pages(account_id, USERNAME) for item in page.items]

    assert shortcodes == [f"Sc{n:04d}" for n in range(1, 61)]
    assert sleeps == [3600]
    assert waits == [3600, 0]
    page_two = [url for url in graph.urls() if "after(C1)" in fields_of(url)]
    assert len(page_two) == 2 and page_two[0] == page_two[1]


def test_usage_header_estimate_sets_the_wait() -> None:
    graph = FakeGraph([make_item(1)])
    usage = json.dumps({"1784": [{"call_count": 100, "estimated_time_to_regain_access": 7}]})
    graph.plan(json_response(error_body(613), 400, {"x-business-use-case-usage": usage}), when="business_discovery")
    sleeps: list[float] = []
    client = GraphClient(TOKEN, transport=graph, sleep=sleeps.append)

    _all_pages(client)
    assert sleeps == [420]


def test_three_waits_then_rate_limited() -> None:
    graph = FakeGraph([make_item(1)])
    for _ in range(4):
        graph.plan(json_response(error_body(17), 400), when="business_discovery")
    sleeps: list[float] = []
    waits: list[int] = []
    client = GraphClient(TOKEN, transport=graph, sleep=sleeps.append, on_wait=waits.append)

    with pytest.raises(InstagramApiError) as caught:
        _all_pages(client)
    assert caught.value.reason == "rate_limited"
    assert sleeps == [3600, 3600, 3600]
    assert waits == [3600, 0, 3600, 0, 3600, 0]


def test_patient_false_fails_fast_on_rate_limit_without_sleeping() -> None:
    graph = FakeGraph([make_item(1)])
    graph.plan(json_response(error_body(4), 400), when="business_discovery")
    sleeps: list[float] = []
    client = GraphClient(TOKEN, transport=graph, sleep=sleeps.append, patient=False)

    with pytest.raises(InstagramApiError) as caught:
        _all_pages(client)
    assert caught.value.reason == "rate_limited"
    assert sleeps == []


def test_server_error_and_network_failure_are_retried_then_succeed() -> None:
    graph = FakeGraph([make_item(1)])
    graph.plan(json_response({}, 500), when="business_discovery")
    graph.plan(URLError("network down"), when="business_discovery")
    sleeps: list[float] = []
    client = GraphClient(TOKEN, transport=graph, sleep=sleeps.append)

    pages = _all_pages(client)
    assert len(pages[0].items) == 1
    assert sleeps == [10, 30]


def test_persistent_outage_stops_with_unavailable_after_three_retries() -> None:
    graph = FakeGraph([make_item(1)])
    for _ in range(4):
        graph.plan(URLError("network down"), when="business_discovery")
    sleeps: list[float] = []
    client = GraphClient(TOKEN, transport=graph, sleep=sleeps.append)

    with pytest.raises(InstagramApiError) as caught:
        _all_pages(client)
    assert caught.value.reason == "unavailable"
    assert sleeps == [10, 30, 90]


def test_redirect_response_is_an_api_error_sent_once_and_never_retried() -> None:
    graph = FakeGraph([make_item(1)])
    # The body would parse as a success, so only the 3xx status can stop it.
    graph.plan(
        json_response({"data": [{"id": ACCOUNT_ID}]}, 302, {"Location": "https://elsewhere.example/"}),
        when="assigned_instagram_accounts",
    )
    sleeps: list[float] = []
    client = GraphClient(TOKEN, transport=graph, sleep=sleeps.append)

    with pytest.raises(InstagramApiError) as caught:
        client.own_account_id()
    assert (caught.value.reason, caught.value.http_status) == ("api_error", 302)
    assert len(graph.requests) == 1
    assert sleeps == []


def _serve(handler: type[BaseHTTPRequestHandler]) -> HTTPServer:
    server = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_default_transport_refuses_redirects_and_never_sends_the_token_to_the_target() -> None:
    """Real urllib on localhost only: the redirect target must never be requested."""

    received: list[str | None] = []

    class Target(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            received.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format: str, *args: object) -> None:
            pass

    target = _serve(Target)
    target_url = f"http://127.0.0.1:{target.server_port}/target"

    class Redirector(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(302)
            self.send_header("Location", target_url)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    redirector = _serve(Redirector)
    try:
        status, _, _ = _default_transport(
            f"http://127.0.0.1:{redirector.server_port}/start", {"Authorization": f"Bearer {TOKEN}"}, 5
        )
    finally:
        redirector.shutdown()
        redirector.server_close()
        target.shutdown()
        target.server_close()

    assert status == 302
    assert received == []


def test_truncated_response_is_retried_then_succeeds() -> None:
    graph = FakeGraph([make_item(1)])
    graph.plan(http.client.IncompleteRead(b'{"data"'), when="business_discovery")
    sleeps: list[float] = []
    client = GraphClient(TOKEN, transport=graph, sleep=sleeps.append)

    pages = _all_pages(client)
    assert len(pages[0].items) == 1
    assert sleeps == [10]


def test_persistent_protocol_error_stops_with_unavailable_after_three_retries() -> None:
    graph = FakeGraph([make_item(1)])
    for _ in range(4):
        graph.plan(http.client.BadStatusLine("garbage"), when="business_discovery")
    sleeps: list[float] = []
    client = GraphClient(TOKEN, transport=graph, sleep=sleeps.append)

    with pytest.raises(InstagramApiError) as caught:
        _all_pages(client)
    assert caught.value.reason == "unavailable"
    assert sleeps == [10, 30, 90]


def test_protocol_error_fails_at_once_when_not_patient() -> None:
    graph = FakeGraph([make_item(1)])
    graph.plan(http.client.IncompleteRead(b""), when="business_discovery")
    sleeps: list[float] = []
    client = GraphClient(TOKEN, transport=graph, sleep=sleeps.append, patient=False)

    with pytest.raises(InstagramApiError) as caught:
        _all_pages(client)
    assert caught.value.reason == "unavailable"
    assert sleeps == []


def test_repeated_cursor_stalls_paging() -> None:
    def page(call: int):
        return json_response({
            "business_discovery": {
                "username": USERNAME, "name": "", "media_count": 100,
                "media": {"data": [make_item(1)], "paging": {"cursors": {"after": "C1"}}},
            },
        })

    with pytest.raises(InstagramApiError) as caught:
        _all_pages(_client(page_transport(page)))
    assert caught.value.reason == "paging_stalled"


def test_page_bound_stops_endless_paging() -> None:
    def page(call: int):
        return json_response({
            "business_discovery": {
                "username": USERNAME, "name": "", "media_count": 0,
                "media": {"data": [make_item(call)], "paging": {"cursors": {"after": f"C{call}"}}},
            },
        })

    client = _client(page_transport(page))
    seen: list[object] = []
    with pytest.raises(InstagramApiError) as caught:
        pages = client.profile_pages(client.own_account_id(), USERNAME)
        seen.extend(pages)
    assert caught.value.reason == "paging_stalled"
    assert len(seen) == 10  # media_count 0 allows 0 // 50 + 10 pages


@pytest.mark.parametrize("token", ["", "has space", "control\x07char", "café-token"])
def test_empty_or_malformed_token_makes_no_request(token: str) -> None:
    graph = FakeGraph([make_item(1)])
    client = GraphClient(token, transport=graph, sleep=lambda seconds: None)

    with pytest.raises(InstagramApiError) as caught:
        client.own_account_id()
    assert caught.value.reason == ("token_missing" if token == "" else "token_invalid")
    assert graph.requests == []


def test_app_usage_header_is_read_defensively() -> None:
    valid = {"X-App-Usage": json.dumps({"call_count": 12, "total_cputime": 3, "total_time": 45})}
    assert _app_usage(valid).text() == "12/3/45"
    assert _app_usage({}) is None
    assert _app_usage({"x-app-usage": "not json"}) is None
    assert _app_usage({"x-app-usage": json.dumps(["not", "an", "object"])}) is None
    # Out-of-range, non-integer and boolean values become absent; the others are kept.
    odd = {"x-app-usage": json.dumps({"call_count": 100001, "total_cputime": "7", "total_time": True})}
    assert _app_usage(odd).text() == "-/-/-"
    edge = {"x-app-usage": json.dumps({"call_count": 100000, "total_cputime": 0, "total_time": 5})}
    assert _app_usage(edge).text() == "100000/0/5"


def test_business_usage_header_takes_the_first_entry_and_never_keeps_the_id() -> None:
    header = {"x-business-use-case-usage": json.dumps({"ID-SENTINEL-do-not-log": [
        {"call_count": 7, "total_cputime": 2, "total_time": 9, "estimated_time_to_regain_access": 0},
        {"call_count": 99, "total_cputime": 99, "total_time": 99},
    ]})}
    usage = _buc_usage(header)
    assert usage.text() == "7/2/9"
    assert "ID-SENTINEL" not in usage.text()
    assert _buc_usage({"x-business-use-case-usage": "[]"}) is None
    assert _buc_usage({"x-business-use-case-usage": json.dumps({"id": []})}) is None


def test_hostile_usage_headers_are_reduced_to_numbers_in_every_line() -> None:
    hostile_app = json.dumps({"call_count": "TOKEN-SENTINEL-do-not-log", "total_cputime": 2, "total_time": 3})
    hostile_buc = json.dumps({"TOKEN-SENTINEL-do-not-log": [
        {"call_count": "TOKEN-SENTINEL-do-not-log", "total_cputime": 4, "total_time": 5},
    ]})
    graph = FakeGraph([make_item(1)])

    def transport(url: str, headers, timeout: float):
        status, response_headers, body = graph(url, headers, timeout)
        return status, {**response_headers, "x-app-usage": hostile_app, "x-business-use-case-usage": hostile_buc}, body

    client = _client(transport)
    _all_pages(client)
    line = client.usage_line()
    assert line == "Instagram API usage: requests=2 app_usage=-/2/3 buc_usage=-/4/5"
    assert "TOKEN-SENTINEL" not in line


def test_rate_limit_wait_reports_one_numbers_only_line_and_keeps_the_latest_usage() -> None:
    graph = FakeGraph([make_item(1)])
    app = json.dumps({"call_count": 91, "total_cputime": 2, "total_time": 3})
    graph.plan(json_response(error_body(4), 400, {"x-app-usage": app}), when="business_discovery")
    lines: list[str] = []
    client = _client(graph, report=lines.append)

    _all_pages(client)

    # The wait line is written when the wait starts, so it counts the requests sent so far.
    assert lines == [
        "Instagram API waiting: http=400 code=4 subcode=- wait=3600 requests=2 app_usage=91/2/3 buc_usage=-/-/-",
    ]
    # The retry's response has no usage header, so the earlier numbers are kept.
    assert client.requests == 3
    assert client.usage_line() == "Instagram API usage: requests=3 app_usage=91/2/3 buc_usage=-/-/-"
