from __future__ import annotations

import json
import time
from pathlib import Path

from gluetun_rotate import provider
from gluetun_rotate.forbidden import Streaming
from gluetun_rotate.gluetun import Rotation
from gluetun_rotate.journal import Journal
from gluetun_rotate.provider import Account, Probe, SourceCheck
from gluetun_rotate.tailer import Tailer
from gluetun_rotate.watcher import Watcher, main
from gluetun_rotate.web import ApiError, Response

UNO = "e8c1a821-d151-40df-8b7a-5b9cbf19d88f"
FORBIDDEN_LINE = (
    f"2026-09-13 13:58:04,112 +0200 ERROR live_proxy.manager Stream process error for channel "
    f"{UNO}: [delaybuf] upstream error HTTPError: HTTP Error 403: Forbidden; retry in 2s"
)

ACCOUNT = Account(
    name="Miglior IPTV",
    server_url="http://provider.example/",
    username="user",
    password="s3cret-pass",
    user_agent="TiviMate/5.1.6 (Android 12)",
)


class FakeDispatcharr:
    def __init__(
        self,
        accounts: list[Account] | None = None,
        fails: bool = False,
        breaks: bool = False,
    ) -> None:
        self._accounts = [ACCOUNT] if accounts is None else accounts
        self.fails = fails
        self.breaks = breaks
        self.streams: list[Streaming] = []
        self.streaming_fails = False

    def accounts(self) -> list[Account]:
        if self.breaks:
            raise ValueError("unknown url type: 'provider.example'")
        if self.fails:
            raise ApiError("GET /api/m3u/accounts/ failed: timed out")
        return list(self._accounts)

    def streaming(self) -> list[Streaming]:
        if self.streaming_fails:
            raise ApiError("GET /proxy/ts/status failed: timed out")
        if self.streams:
            return list(self.streams)
        return [Streaming(channel=UNO, name="Sky Sport Uno FHD", feed="202121.ts")]


class FakeGluetun:
    def __init__(self) -> None:
        self.address = "203.0.113.10"
        self.rotations = 0
        self.moves = True
        self.fails = False
        self.stopped = False
        self.start_checks = 0

    def rotate(self) -> Rotation:
        if self.fails:
            self.stopped = True
            raise ApiError("PUT /v1/vpn/status returned 401")
        before = self.address
        self.rotations += 1
        if self.moves:
            self.address = f"198.51.100.{self.rotations}"
        return Rotation(before=before, after=self.address)

    def start_if_stopped(self) -> bool:
        self.start_checks += 1
        if not self.stopped:
            return False
        self.stopped = False
        return True


class Answers:
    def __init__(self, *statuses: int | None) -> None:
        self.statuses = list(statuses)
        self.last = statuses[-1] if statuses else 200

    def __call__(self, account: Account) -> Probe:
        status = self.statuses.pop(0) if self.statuses else self.last
        return Probe(account=account.name, status=status)


def build(
    tmp_path: Path, answers: Answers, dispatcharr: FakeDispatcharr | None = None
) -> tuple[Watcher, FakeGluetun, Journal]:
    gluetun = FakeGluetun()
    journal = Journal(tmp_path / "journal.jsonl", 200)
    watcher = Watcher(dispatcharr or FakeDispatcharr(), gluetun, journal, prober=answers)
    return watcher, gluetun, journal


def ticks(watcher: Watcher, count: int, start: float = 0.0, step: float = 120.0) -> float:
    now = start
    for _ in range(count):
        watcher.tick(now)
        now += step
    return now


def events(journal: Journal) -> list[str]:
    return [row["event"] for row in journal.read()]


def test_one_refusal_is_not_enough_to_rotate(tmp_path: Path):
    watcher, gluetun, _ = build(tmp_path, Answers(520, 200))
    ticks(watcher, 2)
    assert gluetun.rotations == 0


def test_two_refusals_in_a_row_rotate_the_exit_address(tmp_path: Path):
    watcher, gluetun, journal = build(tmp_path, Answers(520, 520, 200))
    ticks(watcher, 2)
    assert gluetun.rotations == 1
    rotated = journal.read()[-1]
    assert rotated["event"] == "rotated"
    assert rotated["before"] == "203.0.113.10"
    assert rotated["after"] == "198.51.100.1"
    assert rotated["probes"] == ["Miglior IPTV: HTTP 200"]


def test_an_accepted_probe_in_between_starts_the_count_again(tmp_path: Path):
    watcher, gluetun, _ = build(tmp_path, Answers(520, 200, 520, 200))
    ticks(watcher, 4)
    assert gluetun.rotations == 0


def test_a_provider_failing_on_its_own_never_moves_the_tunnel(tmp_path: Path):
    watcher, gluetun, journal = build(tmp_path, Answers(507, 509, 403, 502, None))
    ticks(watcher, 10)
    assert gluetun.rotations == 0
    assert "refused" not in events(journal)


def test_a_second_rotation_waits_for_the_cooldown(tmp_path: Path):
    watcher, gluetun, journal = build(tmp_path, Answers(520))
    ticks(watcher, 4, step=30)
    assert gluetun.rotations == 1
    assert journal.read()[-1]["reason"] == "cooling down after the last rotation"
    ticks(watcher, 1, start=120)
    assert gluetun.rotations == 1
    ticks(watcher, 1, start=150)
    assert gluetun.rotations == 2


def test_no_more_than_three_rotations_an_hour(tmp_path: Path):
    watcher, gluetun, journal = build(tmp_path, Answers(520))
    ticks(watcher, 30, step=120)
    assert gluetun.rotations == 3
    assert "hourly limit reached" in [row.get("reason") for row in journal.read()]
    ticks(watcher, 10, start=3600 + 30 * 120, step=120)
    assert gluetun.rotations > 3


def test_the_limits_hold_across_a_restart_of_the_watcher(tmp_path: Path):
    first, gluetun, _ = build(tmp_path, Answers(520))
    ticks(first, 30, step=120)
    assert gluetun.rotations == 3

    second, gluetun, journal = build(tmp_path, Answers(520))
    ticks(second, 10, start=50_000.0, step=60)
    assert gluetun.rotations == 0
    reasons = {row.get("reason") for row in journal.read() if row["event"] == "skipped"}
    assert reasons == {"cooling down after the last rotation", "hourly limit reached"}


def test_a_rotation_older_than_an_hour_is_forgotten_on_restart(tmp_path: Path):
    (tmp_path / "rotations.json").write_text(
        json.dumps({"rotations": [time.time() - 3700, "broken"]}), encoding="utf-8"
    )
    watcher, gluetun, _ = build(tmp_path, Answers(520, 520, 200))
    ticks(watcher, 2)
    assert gluetun.rotations == 1
    stored = json.loads((tmp_path / "rotations.json").read_text(encoding="utf-8"))
    assert len(stored["rotations"]) == 1
    assert abs(stored["rotations"][0] - time.time()) < 60


def test_a_tunnel_that_comes_back_on_the_same_address_is_a_failure(tmp_path: Path):
    watcher, gluetun, journal = build(tmp_path, Answers(520, 520))
    gluetun.moves = False
    ticks(watcher, 2)
    last = journal.read()[-1]
    assert last["event"] == "failed"
    assert last["detail"] == "the exit address did not change"


def test_a_control_server_error_is_recorded(tmp_path: Path):
    watcher, gluetun, journal = build(tmp_path, Answers(520, 520))
    gluetun.fails = True
    ticks(watcher, 2)
    last = journal.read()[-1]
    assert last["event"] == "failed"
    assert "401" in last["detail"]


def test_a_tunnel_left_stopped_by_a_failed_rotation_is_started_again(tmp_path: Path):
    watcher, gluetun, journal = build(tmp_path, Answers(520, 520, 200))
    gluetun.fails = True
    ticks(watcher, 3)
    names = events(journal)
    assert names.index("restarted") == names.index("failed") + 1
    assert gluetun.stopped is False
    ticks(watcher, 3, start=360)
    assert gluetun.start_checks == 1


def test_a_tunnel_is_never_started_without_a_rotation_of_ours(tmp_path: Path):
    watcher, gluetun, journal = build(tmp_path, Answers(200))
    gluetun.stopped = True
    ticks(watcher, 5)
    assert gluetun.start_checks == 0
    assert "restarted" not in events(journal)


def test_an_unexpected_error_is_recorded_and_the_watcher_goes_on(tmp_path: Path):
    watcher, gluetun, journal = build(tmp_path, Answers(520), FakeDispatcharr(breaks=True))
    watcher.tick_safely(0.0)
    watcher.tick_safely(120.0)
    last = journal.read()[-1]
    assert last["event"] == "error"
    assert "ValueError" in last["detail"]
    assert gluetun.rotations == 0


def test_an_unreachable_dispatcharr_is_recorded_once(tmp_path: Path):
    watcher, gluetun, journal = build(tmp_path, Answers(520), FakeDispatcharr(fails=True))
    ticks(watcher, 20, step=900)
    assert events(journal) == ["api_error"]
    assert gluetun.rotations == 0


def test_without_an_xtream_account_there_is_nothing_to_ask(tmp_path: Path):
    watcher, gluetun, journal = build(tmp_path, Answers(520), FakeDispatcharr(accounts=[]))
    ticks(watcher, 5)
    assert events(journal) == ["skipped"]
    assert gluetun.rotations == 0


def test_the_journal_never_holds_the_account_credentials(tmp_path: Path):
    watcher, _, journal = build(tmp_path, Answers(520, 520, 520, None))
    ticks(watcher, 8)
    written = (tmp_path / "journal.jsonl").read_text(encoding="utf-8")
    assert "s3cret-pass" not in written
    assert all(json.loads(line) for line in written.splitlines())


def test_the_watcher_refuses_to_start_without_both_keys(monkeypatch):
    monkeypatch.delenv("GLUETUN_ROTATE_API_KEY", raising=False)
    monkeypatch.setenv("GLUETUN_ROTATE_GLUETUN_KEY", "k")
    assert main(["--journal", "x"]) == 2


def test_403s_in_the_dispatcharr_log_are_recorded_and_never_rotate(tmp_path: Path):
    log = tmp_path / "dispatcharr.log"
    log.write_text("before the watcher\n", encoding="utf-8")
    journal = Journal(tmp_path / "journal.jsonl", 200)
    gluetun = FakeGluetun()
    watcher = Watcher(
        FakeDispatcharr(), gluetun, journal, prober=Answers(200), stream_log=Tailer(log)
    )
    watcher.tick(0.0)
    with log.open("a", encoding="utf-8") as handle:
        handle.write(FORBIDDEN_LINE + "\n" + FORBIDDEN_LINE + "\n")
    ticks(watcher, 3, start=120.0)
    forbidden = [row for row in journal.read() if row["event"] == "forbidden"]
    assert forbidden == [
        {
            "at": forbidden[0]["at"],
            "event": "forbidden",
            "total": 2,
            "channels": [{"channel": "Sky Sport Uno FHD", "feed": "202121.ts", "count": 2}],
        }
    ]
    assert gluetun.rotations == 0


def test_the_start_says_when_the_dispatcharr_log_is_missing(tmp_path: Path):
    journal = Journal(tmp_path / "journal.jsonl", 200)
    watcher = Watcher(
        FakeDispatcharr(),
        FakeGluetun(),
        journal,
        prober=Answers(200),
        stream_log=Tailer(tmp_path / "absent.log"),
    )
    watcher.stop()
    watcher.run()
    started = journal.read()[0]
    assert started["event"] == "started"
    assert started["stream_log"].startswith("missing: ")


def resetting_provider(monkeypatch) -> None:
    def fake_fetch(url, headers=None, timeout=0.0, **_):
        if "player_api.php" in url:
            raise ApiError("GET failed: [Errno 104] Connection reset by peer", reset=True)
        return Response(status=200, body=b"")

    monkeypatch.setattr(provider, "fetch", fake_fetch)


def test_two_reset_rounds_rotate_when_resets_are_counted(monkeypatch, tmp_path: Path):
    resetting_provider(monkeypatch)
    gluetun = FakeGluetun()
    journal = Journal(tmp_path / "journal.jsonl", 200)
    watcher = Watcher(FakeDispatcharr(), gluetun, journal, count_resets=True)
    ticks(watcher, 2)
    assert gluetun.rotations == 1
    refused = [row for row in journal.read() if row["event"] == "refused"]
    assert refused[0]["probes"][0].startswith("Miglior IPTV: connection reset (")


def test_a_reset_never_rotates_unless_resets_are_counted(monkeypatch, tmp_path: Path):
    resetting_provider(monkeypatch)
    gluetun = FakeGluetun()
    journal = Journal(tmp_path / "journal.jsonl", 200)
    watcher = Watcher(FakeDispatcharr(), gluetun, journal)
    ticks(watcher, 5)
    assert gluetun.rotations == 0
    assert "refused" not in events(journal)


def test_the_start_says_whether_resets_are_counted(tmp_path: Path):
    for counted in (False, True):
        journal = Journal(tmp_path / f"journal-{counted}.jsonl", 200)
        watcher = Watcher(
            FakeDispatcharr(), FakeGluetun(), journal, prober=Answers(200), count_resets=counted
        )
        watcher.stop()
        watcher.run()
        assert journal.read()[0]["count_resets"] is counted


def forbidding_provider(monkeypatch) -> None:
    monkeypatch.setattr(provider, "fetch", lambda url, **_: Response(status=403, body=b""))


def test_two_403_rounds_rotate_when_403s_are_counted(monkeypatch, tmp_path: Path):
    forbidding_provider(monkeypatch)
    gluetun = FakeGluetun()
    journal = Journal(tmp_path / "journal.jsonl", 200)
    watcher = Watcher(FakeDispatcharr(), gluetun, journal, count_403=True)
    ticks(watcher, 1)
    assert gluetun.rotations == 0
    ticks(watcher, 1, start=120.0)
    assert gluetun.rotations == 1
    refused = [row for row in journal.read() if row["event"] == "refused"]
    assert refused[0]["probes"] == ["Miglior IPTV: HTTP 403"]


def test_a_403_never_rotates_unless_403s_are_counted(monkeypatch, tmp_path: Path):
    forbidding_provider(monkeypatch)
    gluetun = FakeGluetun()
    journal = Journal(tmp_path / "journal.jsonl", 200)
    watcher = Watcher(FakeDispatcharr(), gluetun, journal, count_resets=True)
    ticks(watcher, 5)
    assert gluetun.rotations == 0
    assert "refused" not in events(journal)


def test_the_start_says_whether_403s_are_counted(tmp_path: Path):
    for counted in (False, True):
        journal = Journal(tmp_path / f"journal-{counted}.jsonl", 200)
        watcher = Watcher(
            FakeDispatcharr(), FakeGluetun(), journal, prober=Answers(200), count_403=counted
        )
        watcher.stop()
        watcher.run()
        assert journal.read()[0]["count_403"] is counted


BACKUP = Account(
    name="Backup",
    server_url="http://backup.example/",
    username="u2",
    password="p2",
    user_agent="VLC",
)


class ByAccount:
    def __init__(self, statuses: dict[str, int]) -> None:
        self.statuses = statuses

    def __call__(self, account: Account) -> Probe:
        return Probe(account=account.name, status=self.statuses[account.name])


def two_accounts(
    tmp_path: Path, prober: ByAccount, every_account: bool = True
) -> tuple[Watcher, FakeGluetun, Journal]:
    gluetun = FakeGluetun()
    journal = Journal(tmp_path / "journal.jsonl", 200)
    watcher = Watcher(
        FakeDispatcharr(accounts=[ACCOUNT, BACKUP]),
        gluetun,
        journal,
        prober=prober,
        every_account=every_account,
    )
    return watcher, gluetun, journal


def refusals(journal: Journal) -> list[dict]:
    return [row for row in journal.read() if row["event"] == "refused"]


def test_one_account_of_two_refusing_does_not_rotate_with_every_account(tmp_path: Path):
    prober = ByAccount({ACCOUNT.name: 520, BACKUP.name: 200})
    watcher, gluetun, journal = two_accounts(tmp_path, prober)
    ticks(watcher, 5)
    assert gluetun.rotations == 0
    assert refusals(journal) == [
        {
            "at": refusals(journal)[0]["at"],
            "event": "refused",
            "streak": 0,
            "partial": True,
            "probes": ["Miglior IPTV: HTTP 520"],
        }
    ]


def test_a_partial_refusal_is_written_again_only_when_it_changes(tmp_path: Path):
    prober = ByAccount({ACCOUNT.name: 520, BACKUP.name: 200})
    watcher, _gluetun, journal = two_accounts(tmp_path, prober)
    now = ticks(watcher, 3)
    prober.statuses = {ACCOUNT.name: 200, BACKUP.name: 520}
    now = ticks(watcher, 3, start=now)
    prober.statuses = {ACCOUNT.name: 200, BACKUP.name: 200}
    now = ticks(watcher, 1, start=now)
    prober.statuses = {ACCOUNT.name: 520, BACKUP.name: 200}
    ticks(watcher, 3, start=now)
    assert [row["probes"] for row in refusals(journal)] == [
        ["Miglior IPTV: HTTP 520"],
        ["Backup: HTTP 520"],
        ["Miglior IPTV: HTTP 520"],
    ]


def test_every_account_refusing_rotates_with_every_account(tmp_path: Path):
    prober = ByAccount({ACCOUNT.name: 520, BACKUP.name: 521})
    watcher, gluetun, journal = two_accounts(tmp_path, prober)
    ticks(watcher, 2)
    assert gluetun.rotations == 1
    assert [row["streak"] for row in refusals(journal)] == [1, 2]
    assert not any(row.get("partial") for row in refusals(journal))


def test_one_refusing_account_is_enough_without_every_account(tmp_path: Path):
    prober = ByAccount({ACCOUNT.name: 520, BACKUP.name: 200})
    watcher, gluetun, _ = two_accounts(tmp_path, prober, every_account=False)
    ticks(watcher, 2)
    assert gluetun.rotations == 1


def test_every_account_changes_nothing_with_one_account(tmp_path: Path):
    gluetun = FakeGluetun()
    journal = Journal(tmp_path / "journal.jsonl", 200)
    watcher = Watcher(
        FakeDispatcharr(), gluetun, journal, prober=Answers(520, 520, 200), every_account=True
    )
    ticks(watcher, 2)
    assert gluetun.rotations == 1


def test_the_start_says_whether_every_account_must_refuse(tmp_path: Path):
    for every in (False, True):
        journal = Journal(tmp_path / f"journal-{every}.jsonl", 200)
        watcher = Watcher(
            FakeDispatcharr(), FakeGluetun(), journal, prober=Answers(200), every_account=every
        )
        watcher.stop()
        watcher.run()
        assert journal.read()[0]["every_account"] is every


WATCHING = Streaming(
    channel=UNO,
    name="Sky | Sport Uno",
    feed="202121.ts",
    url="http://provider.example/live/user/pass/202121.ts",
    clients=2,
)
ON_THE_CARD = Streaming(
    channel="a61b949d-0000-0000-0000-000000000000",
    name="Sky | Sport 260",
    feed="slate.ts",
    url="http://127.0.0.1:9721/slate.ts",
    clients=1,
)


def test_nobody_is_dropped_while_they_are_watching_a_real_source(tmp_path: Path):
    dispatcharr = FakeDispatcharr()
    dispatcharr.streams = [WATCHING]
    watcher, gluetun, journal = build(tmp_path, Answers(520), dispatcharr)
    ticks(watcher, 6, step=120)
    assert gluetun.rotations == 0
    skipped = [row for row in journal.read() if row["event"] == "skipped"]
    assert len(skipped) == 1
    assert skipped[0]["reason"] == "someone is watching Sky | Sport Uno"


def test_it_rotates_as_soon_as_the_last_viewer_leaves(tmp_path: Path):
    dispatcharr = FakeDispatcharr()
    dispatcharr.streams = [WATCHING]
    watcher, gluetun, _ = build(tmp_path, Answers(520), dispatcharr)
    ticks(watcher, 4, step=120)
    assert gluetun.rotations == 0
    dispatcharr.streams = [ON_THE_CARD]
    ticks(watcher, 2, start=480, step=120)
    assert gluetun.rotations == 1


def test_a_channel_on_the_card_does_not_hold_the_tunnel(tmp_path: Path):
    dispatcharr = FakeDispatcharr()
    dispatcharr.streams = [ON_THE_CARD]
    watcher, gluetun, _ = build(tmp_path, Answers(520), dispatcharr)
    ticks(watcher, 2)
    assert gluetun.rotations == 1


def test_a_status_that_cannot_be_read_does_not_hold_the_tunnel_for_ever(tmp_path: Path):
    dispatcharr = FakeDispatcharr()
    dispatcharr.streaming_fails = True
    watcher, gluetun, _ = build(tmp_path, Answers(520), dispatcharr)
    ticks(watcher, 2)
    assert gluetun.rotations == 1


SOURCE = "http://provider.example/live/user/s3cret-pass/690608.ts"
ATTEMPT_LINE = (
    f"2026-10-06 23:32:50,249 +0200 INFO live_proxy.manager Connection attempt 1/3 for URL: "
    f"{SOURCE} for channel {UNO}"
)


class Checks:
    def __init__(self, *blocked: bool) -> None:
        self.answers = list(blocked)
        self.last = blocked[-1] if blocked else False
        self.asked: list[tuple[str, str]] = []

    def __call__(self, url: str, agent: str) -> SourceCheck:
        self.asked.append((url, agent))
        blocked = self.answers.pop(0) if self.answers else self.last
        return SourceCheck(
            feed="690608.ts",
            edge="blocked.example" if blocked else "open.example",
            status=403 if blocked else 200,
            blocked=blocked,
        )


def with_refusal(
    tmp_path: Path,
    checks: Checks,
    dispatcharr: FakeDispatcharr | None = None,
    every_account: bool = False,
) -> tuple[Watcher, FakeGluetun, Journal]:
    log = tmp_path / "dispatcharr.log"
    log.write_text("before the watcher\n", encoding="utf-8")
    journal = Journal(tmp_path / "journal.jsonl", 200)
    gluetun = FakeGluetun()
    watcher = Watcher(
        dispatcharr or FakeDispatcharr(),
        gluetun,
        journal,
        prober=Answers(200),
        stream_log=Tailer(log),
        checker=checks,
        every_account=every_account,
    )
    watcher.tick(0.0)
    with log.open("a", encoding="utf-8") as handle:
        handle.write(ATTEMPT_LINE + "\n" + FORBIDDEN_LINE + "\n")
    return watcher, gluetun, journal


def test_a_source_behind_the_block_page_rotates_in_one_round(tmp_path: Path):
    checks = Checks(True, False)
    watcher, gluetun, journal = with_refusal(tmp_path, checks)
    watcher.tick(120.0)
    assert gluetun.rotations == 1
    assert checks.asked == [(SOURCE, ACCOUNT.user_agent)]
    rows = journal.read()
    blocked = next(row for row in rows if row["event"] == "blocked")
    assert blocked["feed"] == "690608.ts"
    assert blocked["edge"] == "blocked.example"
    assert rows[-1]["event"] == "rotated"
    assert rows[-1]["cause"] == "blocked"
    assert "s3cret-pass" not in (tmp_path / "journal.jsonl").read_text(encoding="utf-8")


def test_a_blocked_source_alone_does_not_rotate_two_accounts_with_every_account(tmp_path: Path):
    dispatcharr = FakeDispatcharr(accounts=[ACCOUNT, BACKUP])
    watcher, gluetun, journal = with_refusal(tmp_path, Checks(True), dispatcharr, True)
    ticks(watcher, 3, start=120.0)
    assert gluetun.rotations == 0
    assert "blocked" in events(journal)


def test_a_blocked_source_still_rotates_one_account_with_every_account(tmp_path: Path):
    watcher, gluetun, _ = with_refusal(tmp_path, Checks(True, False), every_account=True)
    watcher.tick(120.0)
    assert gluetun.rotations == 1


def test_a_403_that_is_not_the_block_page_does_not_rotate(tmp_path: Path):
    watcher, gluetun, journal = with_refusal(tmp_path, Checks(False))
    ticks(watcher, 3, start=120.0)
    assert gluetun.rotations == 0
    assert "blocked" not in events(journal)


def test_the_blocked_source_is_checked_again_until_it_opens(tmp_path: Path):
    checks = Checks(True, True, False)
    watcher, gluetun, journal = with_refusal(tmp_path, checks)
    ticks(watcher, 4, start=120.0, step=120.0)
    assert gluetun.rotations == 2
    assert len(checks.asked) == 3
    assert events(journal).count("unblocked") == 1


def test_a_blocked_source_waits_while_someone_watches_the_provider(tmp_path: Path):
    dispatcharr = FakeDispatcharr()
    dispatcharr.streams = [
        Streaming(
            channel="other",
            name="Rai 1",
            feed="460468.ts",
            url="http://provider.example/live/user/pass/460468.ts",
            clients=1,
        )
    ]
    watcher, gluetun, journal = with_refusal(tmp_path, Checks(True), dispatcharr)
    ticks(watcher, 3, start=120.0)
    assert gluetun.rotations == 0
    assert journal.read()[-1]["reason"] == "someone is watching Rai 1"


MASKED_SOURCE = "http://[provider_host]/live/[username]/[password]/690608.ts"
MASKED_ATTEMPT = (
    f"2026-11-17 21:00:00,000 +0100 INFO live_proxy.manager Connection attempt 1/3 for URL: "
    f"{MASKED_SOURCE} for channel {UNO}"
)


def with_masked_refusal(
    tmp_path: Path, checks: Checks, dispatcharr: FakeDispatcharr | None = None
) -> tuple[Watcher, FakeGluetun, Journal]:
    log = tmp_path / "dispatcharr.log"
    log.write_text("before the watcher\n", encoding="utf-8")
    journal = Journal(tmp_path / "journal.jsonl", 200)
    gluetun = FakeGluetun()
    watcher = Watcher(
        dispatcharr or FakeDispatcharr(),
        gluetun,
        journal,
        prober=Answers(200, 520, 520),
        stream_log=Tailer(log),
        checker=checks,
    )
    watcher.tick(0.0)
    with log.open("a", encoding="utf-8") as handle:
        handle.write(MASKED_ATTEMPT + "\n" + FORBIDDEN_LINE + "\n")
    return watcher, gluetun, journal


def test_a_masked_403_still_lets_the_probe_run_in_the_same_round(tmp_path: Path):
    watcher, _gluetun, journal = with_masked_refusal(tmp_path, Checks(False))
    watcher.tick(120.0)
    assert "refused" in events(journal)
    assert "error" not in events(journal)


def test_a_masked_source_is_checked_with_the_url_of_the_only_account(tmp_path: Path):
    checks = Checks(True, False)
    watcher, gluetun, journal = with_masked_refusal(tmp_path, checks)
    watcher.tick(120.0)
    assert checks.asked == [(SOURCE, ACCOUNT.user_agent)]
    assert "s3cret-pass" not in (tmp_path / "journal.jsonl").read_text(encoding="utf-8")


def test_a_masked_source_with_two_accounts_is_skipped_and_said(tmp_path: Path):
    other = Account(
        name="Other",
        server_url="http://other.example/",
        username="u2",
        password="p2",
        user_agent="VLC",
    )
    checks = Checks(True)
    dispatcharr = FakeDispatcharr(accounts=[ACCOUNT, other])
    watcher, _gluetun, journal = with_masked_refusal(tmp_path, checks, dispatcharr)
    watcher.tick(120.0)
    assert checks.asked == []
    skipped = [row for row in journal.read() if row["event"] == "skipped"]
    assert skipped[-1]["feed"] == "690608.ts"
