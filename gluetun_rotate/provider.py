from __future__ import annotations

import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from .constants import (
    BLOCK_CHECK_BYTES,
    BLOCK_PAGE_MARKER,
    PROBE_TIMEOUT_SECONDS,
    REFUSED_STATUSES,
)
from .forbidden import Streaming, feed_of, host_of, is_masked, path_of
from .web import ApiError, fetch, request_json

XTREAM_CODES = "XC"


@dataclass(frozen=True)
class Account:
    name: str
    server_url: str
    username: str
    password: str
    user_agent: str

    def probe_url(self) -> str:
        query = urllib.parse.urlencode({"username": self.username, "password": self.password})
        return f"{self.server_url.rstrip('/')}/player_api.php?{query}"


@dataclass(frozen=True)
class Probe:
    account: str
    status: int | None
    detail: str = ""
    reset: bool = False
    count_resets: bool = False
    count_403: bool = False

    @property
    def refused(self) -> bool:
        if self.status is None:
            return self.reset and self.count_resets
        return self.status in REFUSED_STATUSES or (self.status == 403 and self.count_403)

    def describe(self) -> str:
        if self.status is None and self.reset:
            return f"{self.account}: connection reset ({self.detail})"
        if self.status is None:
            return f"{self.account}: no answer ({self.detail})"
        return f"{self.account}: HTTP {self.status}"


def one_refusal_is_enough(accounts: int, every_account: bool) -> bool:
    return not every_account or accounts <= 1


def refuses_the_address(results: Sequence[Probe], every_account: bool = False) -> bool:
    refused = sum(1 for result in results if result.refused)
    if not refused:
        return False
    return one_refusal_is_enough(len(results), every_account) or refused == len(results)


def probe(
    account: Account,
    timeout: float = PROBE_TIMEOUT_SECONDS,
    count_resets: bool = False,
    count_403: bool = False,
) -> Probe:
    headers = {"User-Agent": account.user_agent} if account.user_agent else {}
    try:
        response = fetch(account.probe_url(), headers=headers, timeout=timeout)
    except ApiError as error:
        return Probe(
            account=account.name,
            status=None,
            detail=str(error),
            reset=error.reset,
            count_resets=count_resets,
        )
    return Probe(
        account=account.name,
        status=response.status,
        count_resets=count_resets,
        count_403=count_403,
    )


@dataclass(frozen=True)
class SourceCheck:
    feed: str
    edge: str
    status: int | None
    blocked: bool = False
    detail: str = ""


def check_source(
    url: str,
    user_agent: str,
    timeout: float = PROBE_TIMEOUT_SECONDS,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> SourceCheck:
    feed = feed_of(url)
    headers = {"User-Agent": user_agent} if user_agent else {}
    request = urllib.request.Request(url, headers=headers)
    try:
        with opener(request, timeout=timeout) as response:
            return SourceCheck(feed=feed, edge=_host(response.geturl()), status=response.status)
    except urllib.error.HTTPError as error:
        body = error.read(BLOCK_CHECK_BYTES) or b""
        return SourceCheck(
            feed=feed,
            edge=_host(error.geturl() or url),
            status=int(error.code),
            blocked=error.code == 403 and BLOCK_PAGE_MARKER in body,
        )
    except (urllib.error.URLError, OSError) as error:
        reason = getattr(error, "reason", error)
        return SourceCheck(feed=feed, edge=_host(url), status=None, detail=str(reason))


def _host(url: str) -> str:
    return host_of(url)


def unmasked(url: str, accounts: Sequence[Account]) -> str | None:
    if not is_masked(url):
        return url
    if len(accounts) != 1:
        return None
    account = accounts[0]
    origin = urllib.parse.urlsplit(account.server_url)
    path = path_of(url)
    path = path.replace("[username]", urllib.parse.quote(account.username, safe=""))
    path = path.replace("[password]", urllib.parse.quote(account.password, safe=""))
    if "[" in path or not origin.netloc:
        return None
    return f"{origin.scheme}://{origin.netloc}{path}"


def _rows(payload: object) -> list[dict]:
    if isinstance(payload, dict):
        payload = payload.get("results", [])
    if not isinstance(payload, list):
        return []
    return [row for row in payload if isinstance(row, dict)]


def _as_int(value: object) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return 0


class Dispatcharr:
    def __init__(self, base_url: str, api_key: str) -> None:
        self.base_url = base_url
        self.api_key = api_key

    def accounts(self) -> list[Account]:
        rows = [row for row in _rows(self._get("/api/m3u/accounts/")) if _usable(row)]
        default_agent: str | None = None
        found: list[Account] = []
        for row in rows:
            agent_id = _as_int(row.get("user_agent"))
            if agent_id:
                agent = self._user_agent(agent_id)
            else:
                if default_agent is None:
                    default_agent = self._default_user_agent()
                agent = default_agent
            found.append(
                Account(
                    name=str(row.get("name") or row.get("id")),
                    server_url=str(row["server_url"]),
                    username=str(row["username"]),
                    password=str(row["password"]),
                    user_agent=agent,
                )
            )
        return found

    def streaming(self) -> list[Streaming]:
        payload = self._get("/proxy/ts/status")
        rows = payload.get("channels", []) if isinstance(payload, dict) else []
        return [
            Streaming(
                channel=str(row.get("channel_id") or ""),
                name=str(row.get("channel_name") or ""),
                feed=feed_of(str(row.get("url") or "")),
                url=str(row.get("url") or ""),
                clients=_as_int(row.get("client_count")) or 0,
            )
            for row in rows
            if isinstance(row, dict)
        ]

    def _default_user_agent(self) -> str:
        for row in _rows(self._get("/api/core/settings/")):
            value = row.get("value")
            if row.get("key") == "stream_settings" and isinstance(value, dict):
                agent_id = _as_int(value.get("default_user_agent"))
                return self._user_agent(agent_id) if agent_id else ""
        return ""

    def _user_agent(self, agent_id: int) -> str:
        payload = self._get(f"/api/core/useragents/{agent_id}/")
        return str(payload.get("user_agent") or "") if isinstance(payload, dict) else ""

    def _get(self, path: str) -> object:
        return request_json(self.base_url, path, headers={"X-API-Key": self.api_key})


def _usable(row: dict) -> bool:
    return (
        row.get("account_type") == XTREAM_CODES
        and bool(row.get("is_active"))
        and all(row.get(key) for key in ("server_url", "username", "password"))
    )
