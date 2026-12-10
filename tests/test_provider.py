from __future__ import annotations

import io
import urllib.error
import urllib.parse

import pytest

from gluetun_rotate import provider, web
from gluetun_rotate.provider import (
    Account,
    Dispatcharr,
    Probe,
    check_source,
    probe,
    unmasked,
)
from gluetun_rotate.web import ApiError, Response, fetch

ACCOUNT = Account(
    name="Miglior IPTV",
    server_url="http://provider.example/",
    username="user",
    password="p@ss word",
    user_agent="TiviMate/5.1.6 (Android 12)",
)


def test_the_probe_asks_the_account_endpoint_with_encoded_credentials():
    parsed = urllib.parse.urlsplit(ACCOUNT.probe_url())
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == (
        "http://provider.example/player_api.php"
    )
    assert urllib.parse.parse_qs(parsed.query) == {"username": ["user"], "password": ["p@ss word"]}


@pytest.mark.parametrize("status", [520, 521, 522, 523, 524, 525, 526, 527])
def test_cloudflare_origin_errors_count_as_a_refused_address(status):
    assert Probe(account="x", status=status).refused is True


@pytest.mark.parametrize("status", [200, 403, 404, 502, 503, 507, 509, None])
def test_everything_else_is_not_a_refused_address(status):
    assert Probe(account="x", status=status).refused is False


def test_the_probe_sends_the_account_user_agent(monkeypatch):
    seen = {}

    def fake_fetch(url, headers=None, timeout=0.0, **_):
        seen.update(headers or {})
        return Response(status=520, body=b"")

    monkeypatch.setattr(provider, "fetch", fake_fetch)
    result = probe(ACCOUNT)
    assert result == Probe(account="Miglior IPTV", status=520)
    assert seen["User-Agent"] == "TiviMate/5.1.6 (Android 12)"


def test_a_probe_without_an_answer_is_reported_without_the_credentials(monkeypatch):
    def fake_fetch(url, headers=None, timeout=0.0, **_):
        raise ApiError("GET failed: timed out")

    monkeypatch.setattr(provider, "fetch", fake_fetch)
    result = probe(ACCOUNT)
    assert result.status is None
    assert result.refused is False
    assert "p@ss" not in result.describe()
    assert "user" not in result.describe().replace("Miglior IPTV", "")


def resetting(error: Exception):
    def fake_fetch(url, headers=None, timeout=0.0, **_):
        raise ApiError(f"GET failed: {error}", reset=isinstance(error, ConnectionError))

    return fake_fetch


def test_a_reset_connection_counts_only_when_resets_are_counted(monkeypatch):
    monkeypatch.setattr(provider, "fetch", resetting(ConnectionResetError(104, "reset by peer")))
    assert probe(ACCOUNT).refused is False
    counted = probe(ACCOUNT, count_resets=True)
    assert counted.refused is True
    assert counted.describe().startswith("Miglior IPTV: connection reset (")
    assert "p@ss" not in counted.describe()


def test_a_timeout_is_never_a_refused_address(monkeypatch):
    monkeypatch.setattr(provider, "fetch", resetting(TimeoutError("timed out")))
    assert probe(ACCOUNT, count_resets=True).refused is False


def test_a_cloudflare_refusal_counts_with_or_without_resets(monkeypatch):
    monkeypatch.setattr(provider, "fetch", lambda url, **_: Response(status=520, body=b""))
    assert probe(ACCOUNT).refused is True
    assert probe(ACCOUNT, count_resets=True).refused is True
    assert probe(ACCOUNT, count_403=True).refused is True


def test_a_plain_403_counts_only_when_403s_are_counted(monkeypatch):
    monkeypatch.setattr(provider, "fetch", lambda url, **_: Response(status=403, body=b""))
    assert probe(ACCOUNT).refused is False
    assert probe(ACCOUNT, count_resets=True).refused is False
    counted = probe(ACCOUNT, count_403=True)
    assert counted.refused is True
    assert counted.describe() == "Miglior IPTV: HTTP 403"


@pytest.mark.parametrize("status", [200, 401, 404, 502, 503, 507, 509])
def test_counting_403s_leaves_every_other_answer_as_it_was(status):
    assert Probe(account="x", status=status, count_403=True).refused is False


def test_counting_403s_does_not_count_a_reset(monkeypatch):
    monkeypatch.setattr(provider, "fetch", resetting(ConnectionResetError(104, "reset by peer")))
    assert probe(ACCOUNT, count_403=True).refused is False


@pytest.mark.parametrize(
    ("cause", "reset"),
    [
        (ConnectionResetError(104, "Connection reset by peer"), True),
        (urllib.error.URLError(ConnectionRefusedError(111, "Connection refused")), True),
        (urllib.error.URLError(TimeoutError("timed out")), False),
        (urllib.error.URLError("Name or service not known"), False),
    ],
)
def test_fetch_tells_a_reset_connection_apart(monkeypatch, cause, reset):
    def opener(request, timeout=0.0):
        raise cause

    monkeypatch.setattr(web.urllib.request, "urlopen", opener)
    with pytest.raises(ApiError) as raised:
        fetch("http://provider.example/player_api.php")
    assert raised.value.reset is reset


ROUTES = {
    "/api/m3u/accounts/": [
        {"id": 1, "name": "custom", "account_type": "STD", "is_active": True},
        {"id": 3, "name": "Dummy", "account_type": "XC", "is_active": True, "server_url": ""},
        {
            "id": 2,
            "name": "Miglior IPTV",
            "account_type": "XC",
            "is_active": True,
            "server_url": "http://provider.example/",
            "username": "user",
            "password": "pass",
            "user_agent": None,
        },
        {
            "id": 4,
            "name": "Backup",
            "account_type": "XC",
            "is_active": True,
            "server_url": "http://backup.example",
            "username": "u2",
            "password": "p2",
            "user_agent": 2,
        },
        {
            "id": 5,
            "name": "Old",
            "account_type": "XC",
            "is_active": False,
            "server_url": "http://old.example",
            "username": "u3",
            "password": "p3",
        },
    ],
    "/api/core/settings/": [
        {"key": "epg_settings", "value": {}},
        {"key": "stream_settings", "value": {"default_user_agent": 1}},
    ],
    "/api/core/useragents/1/": {"id": 1, "user_agent": "TiviMate/5.1.6 (Android 12)"},
    "/api/core/useragents/2/": {"id": 2, "user_agent": "VLC/3.0.21 LibVLC/3.0.21"},
}


def test_only_active_xtream_accounts_with_credentials_are_probed(monkeypatch):
    monkeypatch.setattr(provider, "request_json", lambda base, path, **_: ROUTES[path])
    accounts = Dispatcharr("http://127.0.0.1:9191", "key").accounts()
    assert [(a.name, a.user_agent) for a in accounts] == [
        ("Miglior IPTV", "TiviMate/5.1.6 (Android 12)"),
        ("Backup", "VLC/3.0.21 LibVLC/3.0.21"),
    ]


SOURCE = "http://provider.example/live/user/pass/690608.ts"
EDGE = "http://blocked.example/live/play/token/690608"
BLOCK_PAGE = b"<html><head><title>Website Access Blocked</title></head><body>Error HTTP 403</body>"


class Opened:
    def __init__(self, url: str) -> None:
        self.url = url
        self.status = 200
        self.read_bytes = 0

    def geturl(self) -> str:
        return self.url

    def read(self, size: int = -1) -> bytes:
        self.read_bytes += 1
        return b"\x47" * 188

    def __enter__(self) -> Opened:
        return self

    def __exit__(self, *_: object) -> None:
        return None


def refusing(body: bytes, code: int = 403):
    def opener(request, timeout=0.0):
        raise urllib.error.HTTPError(EDGE, code, "Forbidden", {}, io.BytesIO(body))

    return opener


def test_the_cloudflare_block_page_marks_the_source_blocked():
    check = check_source(SOURCE, "VLC/3.0.20", opener=refusing(BLOCK_PAGE))
    assert check.blocked is True
    assert check.status == 403
    assert check.feed == "690608.ts"
    assert check.edge == "blocked.example"


def test_a_plain_403_is_not_a_block():
    check = check_source(SOURCE, "VLC/3.0.20", opener=refusing(b"Forbidden"))
    assert check.blocked is False
    assert check.status == 403


def test_the_block_page_text_with_another_status_is_not_a_block():
    check = check_source(SOURCE, "VLC/3.0.20", opener=refusing(BLOCK_PAGE, code=503))
    assert check.blocked is False


def test_an_open_source_is_closed_without_reading_the_stream():
    opened = Opened("http://open.example/live/play/token/690608")
    seen = {}

    def opener(request, timeout=0.0):
        seen["agent"] = request.get_header("User-agent")
        return opened

    check = check_source(SOURCE, "VLC/3.0.20", opener=opener)
    assert check.status == 200
    assert check.blocked is False
    assert check.edge == "open.example"
    assert opened.read_bytes == 0
    assert seen["agent"] == "VLC/3.0.20"


def test_an_unreachable_source_is_reported_without_raising():
    def opener(request, timeout=0.0):
        raise urllib.error.URLError("Name or service not known")

    check = check_source(SOURCE, "", opener=opener)
    assert check.status is None
    assert check.blocked is False
    assert "Name or service not known" in check.detail


MASKED = "http://[provider_host]/live/[username]/[password]/542037.ts"
SECOND = Account(
    name="Other",
    server_url="http://other.example:8080",
    username="u2",
    password="p2",
    user_agent="VLC",
)


def test_a_masked_source_is_rebuilt_from_the_only_account():
    account = Account(
        name="Miglior IPTV",
        server_url="http://provider.example:8080/",
        username="user",
        password="s3cret/pass",
        user_agent="TiviMate",
    )
    assert unmasked(MASKED, [account]) == (
        "http://provider.example:8080/live/user/s3cret%2Fpass/542037.ts"
    )


def test_a_masked_source_with_two_accounts_cannot_be_rebuilt():
    assert unmasked(MASKED, [ACCOUNT, SECOND]) is None


def test_a_plain_source_is_left_as_it_is():
    plain = "http://provider.example/live/user/pass/542037.ts"
    assert unmasked(plain, [ACCOUNT, SECOND]) == plain


def test_a_masked_source_with_an_unknown_placeholder_is_not_guessed():
    assert unmasked("http://[provider_host]/live/[token]/542037.ts", [ACCOUNT]) is None
