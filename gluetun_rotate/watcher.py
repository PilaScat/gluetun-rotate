from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path
from typing import Protocol

from .constants import (
    ACCOUNTS_REFRESH_SECONDS,
    API_KEY_ENV,
    DEFAULT_API_URL,
    DEFAULT_DISPATCHARR_LOG,
    DEFAULT_GLUETUN_URL,
    GLUETUN_KEY_ENV,
    MAX_BLOCK_CHECKS,
    MAX_RECENT_EVENTS,
    MAX_ROTATIONS_PER_HOUR,
    PROBE_INTERVAL_SECONDS,
    REFUSALS_BEFORE_ROTATING,
    ROTATION_COOLDOWN_SECONDS,
)
from .forbidden import Streaming, count_forbidden, describe, feed_of, is_masked, refused_urls
from .gluetun import Gluetun, Rotation
from .journal import Journal
from .provider import (
    Account,
    Dispatcharr,
    Probe,
    SourceCheck,
    check_source,
    one_refusal_is_enough,
    probe,
    refuses_the_address,
    unmasked,
)
from .state import load, save
from .tailer import Tailer
from .viewers import describe_watched, from_the_provider, watched
from .web import ApiError

HOUR_SECONDS = 3600.0
ROTATIONS_FILE = "rotations.json"


class AccountSource(Protocol):
    def accounts(self) -> list[Account]: ...

    def streaming(self) -> list[Streaming]: ...


class Rotator(Protocol):
    def rotate(self) -> Rotation: ...

    def start_if_stopped(self) -> bool: ...


def arguments(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="gluetun_rotate")
    parser.add_argument("--api-url", default=DEFAULT_API_URL)
    parser.add_argument("--gluetun-url", default=DEFAULT_GLUETUN_URL)
    parser.add_argument("--dispatcharr-log", default=DEFAULT_DISPATCHARR_LOG)
    parser.add_argument("--journal", required=True)
    parser.add_argument("--count-resets", action="store_true")
    parser.add_argument("--count-403", action="store_true")
    parser.add_argument("--every-account", action="store_true")
    return parser.parse_args(argv)


class Watcher:
    def __init__(
        self,
        dispatcharr: AccountSource,
        gluetun: Rotator,
        journal: Journal,
        prober: Callable[[Account], Probe] | None = None,
        interval_seconds: float = PROBE_INTERVAL_SECONDS,
        refusals: int = REFUSALS_BEFORE_ROTATING,
        cooldown_seconds: float = ROTATION_COOLDOWN_SECONDS,
        rotations_per_hour: int = MAX_ROTATIONS_PER_HOUR,
        accounts_refresh_seconds: float = ACCOUNTS_REFRESH_SECONDS,
        stream_log: Tailer | None = None,
        checker: Callable[[str, str], SourceCheck] = check_source,
        count_resets: bool = False,
        count_403: bool = False,
        every_account: bool = False,
    ) -> None:
        self._dispatcharr = dispatcharr
        self._gluetun = gluetun
        self._journal = journal
        self._prober = prober or partial(probe, count_resets=count_resets, count_403=count_403)
        self._count_resets = count_resets
        self._count_403 = count_403
        self._every_account = every_account
        self._partly_refused: tuple[str, ...] = ()
        self._interval_seconds = interval_seconds
        self._refusals = max(refusals, 1)
        self._cooldown_seconds = cooldown_seconds
        self._rotations_per_hour = max(rotations_per_hour, 1)
        self._accounts_refresh_seconds = accounts_refresh_seconds
        self._stream_log = stream_log
        self._checker = checker
        self._blocked: dict[str, SourceCheck] = {}
        self._accounts: list[Account] = []
        self._accounts_at: float | None = None
        self._accounts_failing = False
        self._reported_no_accounts = False
        self._streak = 0
        self._rotations: deque[float] = deque()
        self._rotations_path = journal.path.with_name(ROTATIONS_FILE)
        self._recalled = self._recall_rotations()
        self._tunnel_may_be_stopped = False
        self._skipped_for = ""
        self._stopping = threading.Event()

    def stop(self, *_: object) -> None:
        self._stopping.set()

    def run(self) -> int:
        self._journal.write(
            "started",
            interval_seconds=self._interval_seconds,
            refusals=self._refusals,
            stream_log=self._stream_log_status(),
            count_resets=self._count_resets,
            count_403=self._count_403,
            every_account=self._every_account,
        )
        while not self._stopping.is_set():
            self.tick_safely(time.monotonic())
            self._stopping.wait(self._interval_seconds)
        self._journal.write("stopped")
        return 0

    def tick_safely(self, now: float) -> None:
        try:
            self.tick(now)
        except Exception as error:
            self._journal.write("error", detail=f"{type(error).__name__}: {error}")

    def tick(self, now: float) -> None:
        self._restore_rotations(now)
        self._restart_a_tunnel_left_stopped()
        refused_sources = self._record_forbidden_safely()
        accounts = self._current_accounts(now)
        if not accounts:
            return
        blocked = self._check_blocked(self._readable(refused_sources, accounts), accounts)
        results = list(map(self._prober, accounts))
        refused = [result for result in results if result.refused]
        if refuses_the_address(results, self._every_account):
            self._partly_refused = ()
            self._streak += 1
            self._journal.write(
                "refused", streak=self._streak, probes=[result.describe() for result in refused]
            )
        else:
            self._note_partly_refused(refused)
            if self._streak >= self._refusals:
                self._journal.write("accepted", after_refusals=self._streak)
            self._streak = 0
        if self._streak >= self._refusals:
            self._rotate(now, cause="refused")
        elif blocked and one_refusal_is_enough(len(accounts), self._every_account):
            self._rotate(now, cause="blocked")

    def _note_partly_refused(self, refused: list[Probe]) -> None:
        accounts = tuple(sorted(result.account for result in refused))
        if accounts and accounts != self._partly_refused:
            self._journal.write(
                "refused",
                streak=0,
                partial=True,
                probes=[result.describe() for result in refused],
            )
        self._partly_refused = accounts

    def _check_blocked(self, refused_sources: list[str], accounts: list[Account]) -> bool:
        agent = accounts[0].user_agent
        candidates = list(self._blocked) + [
            url for url in refused_sources if url not in self._blocked
        ]
        for url in candidates[:MAX_BLOCK_CHECKS]:
            check = self._checker(url, agent)
            if check.blocked:
                if url not in self._blocked:
                    self._journal.write("blocked", feed=check.feed, edge=check.edge)
                self._blocked[url] = check
            elif url in self._blocked:
                del self._blocked[url]
                self._journal.write(
                    "unblocked", feed=check.feed, edge=check.edge, status=check.status
                )
        return bool(self._blocked)

    def _rotate(self, now: float, cause: str) -> None:
        reason = self._held_back(now)
        if reason:
            if reason != self._skipped_for:
                self._journal.write("skipped", reason=reason)
                self._skipped_for = reason
            return
        self._skipped_for = ""
        self._rotations.append(now)
        self._keep_rotations(now)
        try:
            rotation = self._gluetun.rotate()
        except ApiError as error:
            self._tunnel_may_be_stopped = True
            self._journal.write("failed", detail=str(error))
            return
        if not rotation.moved:
            self._journal.write(
                "failed",
                detail="the exit address did not change",
                before=rotation.before,
                after=rotation.after,
                stop_confirmed=rotation.stop_confirmed,
            )
            return
        self._streak = 0
        self._journal.write(
            "rotated",
            cause=cause,
            before=rotation.before,
            after=rotation.after,
            stop_confirmed=rotation.stop_confirmed,
            probes=[result.describe() for result in map(self._prober, self._accounts)],
        )

    def _restart_a_tunnel_left_stopped(self) -> None:
        if not self._tunnel_may_be_stopped:
            return
        try:
            restarted = self._gluetun.start_if_stopped()
        except ApiError:
            return
        self._tunnel_may_be_stopped = False
        if restarted:
            self._journal.write("restarted")

    def _record_forbidden(self) -> list[str]:
        if self._stream_log is None:
            return []
        lines = list(self._stream_log.read())
        counts = count_forbidden(lines)
        if not counts:
            return []
        try:
            streaming = self._dispatcharr.streaming()
        except ApiError:
            streaming = []
        self._journal.write(
            "forbidden", total=sum(counts.values()), channels=describe(counts, streaming)
        )
        return [url for url in refused_urls(lines) if from_the_provider(url) or is_masked(url)]

    def _record_forbidden_safely(self) -> list[str]:
        try:
            return self._record_forbidden()
        except Exception as error:
            detail = f"{type(error).__name__}: {error}"
            self._journal.write("error", where="forbidden", detail=detail)
            return []

    def _readable(self, urls: list[str], accounts: list[Account]) -> list[str]:
        readable = []
        for url in urls:
            source = unmasked(url, accounts)
            if source is None:
                self._journal.write(
                    "skipped",
                    reason="a masked source URL fits more than one account",
                    feed=feed_of(url),
                )
                continue
            readable.append(source)
        return readable

    def _stream_log_status(self) -> str:
        if self._stream_log is None:
            return "off"
        if not self._stream_log.path.is_file():
            return f"missing: {self._stream_log.path}"
        return str(self._stream_log.path)

    def _held_back(self, now: float) -> str:
        viewers = self._watching()
        if viewers:
            return f"someone is watching {describe_watched(viewers)}"
        while self._rotations and now - self._rotations[0] >= HOUR_SECONDS:
            self._rotations.popleft()
        if self._rotations and now - self._rotations[-1] < self._cooldown_seconds:
            return "cooling down after the last rotation"
        if len(self._rotations) >= self._rotations_per_hour:
            return "hourly limit reached"
        return ""

    def _watching(self) -> list[Streaming]:
        try:
            return watched(self._dispatcharr.streaming())
        except ApiError:
            return []

    def _recall_rotations(self) -> list[float]:
        stored = load(self._rotations_path).get("rotations")
        if not isinstance(stored, list):
            return []
        return sorted(float(moment) for moment in stored if isinstance(moment, int | float))

    def _restore_rotations(self, now: float) -> None:
        if not self._recalled:
            return
        wall = time.time()
        restored = [
            now - (wall - moment)
            for moment in self._recalled
            if 0 <= wall - moment < HOUR_SECONDS
        ]
        self._rotations = deque([*restored, *self._rotations])
        self._recalled = []

    def _keep_rotations(self, now: float) -> None:
        wall = time.time()
        save(
            self._rotations_path,
            {
                "rotations": [
                    wall - (now - moment)
                    for moment in self._rotations
                    if now - moment < HOUR_SECONDS
                ]
            },
        )

    def _current_accounts(self, now: float) -> list[Account]:
        due = (
            self._accounts_at is None
            or now - self._accounts_at >= self._accounts_refresh_seconds
        )
        if due:
            try:
                self._accounts = self._dispatcharr.accounts()
                self._accounts_at = now
                self._accounts_failing = False
            except ApiError as error:
                if not self._accounts_failing:
                    self._journal.write("api_error", where="accounts", detail=str(error))
                self._accounts_failing = True
        if not self._accounts and not self._accounts_failing and not self._reported_no_accounts:
            self._journal.write("skipped", reason="no active Xtream Codes account to ask")
            self._reported_no_accounts = True
        return self._accounts


def main(argv: Sequence[str] | None = None) -> int:
    options = arguments(argv)
    api_key = os.environ.get(API_KEY_ENV, "")
    gluetun_key = os.environ.get(GLUETUN_KEY_ENV, "")
    if not api_key or not gluetun_key:
        print(f"{API_KEY_ENV} and {GLUETUN_KEY_ENV} must both be set", file=sys.stderr)
        return 2
    watcher = Watcher(
        Dispatcharr(options.api_url, api_key),
        Gluetun(options.gluetun_url, gluetun_key),
        Journal(Path(options.journal), MAX_RECENT_EVENTS),
        stream_log=Tailer(Path(options.dispatcharr_log)),
        count_resets=options.count_resets,
        count_403=options.count_403,
        every_account=options.every_account,
    )
    for name in ("SIGTERM", "SIGINT"):
        number = getattr(signal, name, None)
        if number is not None:
            signal.signal(number, watcher.stop)
    return watcher.run()


if __name__ == "__main__":
    raise SystemExit(main())
