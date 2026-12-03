import asyncio
import gc
import threading
import time
from collections.abc import Callable

import pytest
from _bearer import fake_access_token

from polymarket import BearerCredentials
from polymarket._internal.actions.identity import AccessTokenGrant, IssuedTokens
from polymarket._internal.auth_session import AsyncAuthSession, SyncAuthSession
from polymarket.errors import (
    PolymarketError,
    RateLimitError,
    RequestRejectedError,
    TransportError,
    UnexpectedResponseError,
)
from polymarket.types import EvmAddress

SIGNER = "0x19E7E376E7C213B7E7e7e46cc70A5dD086DAff2A"
WALLET = "0x00000000000000000000000000000000000000aa"
OTHER_SIGNER = "0x00000000000000000000000000000000000000cc"


class FakeClock:
    def __init__(self, now: float = 1_700_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class RecordedTimers:
    """Capture renewal timers instead of starting threads."""

    def __init__(self) -> None:
        self.delays: list[float] = []
        self.callbacks: list[Callable[[], None]] = []

    def __call__(self, delay: float, callback: Callable[[], None]) -> "RecordedTimers":
        self.delays.append(delay)
        self.callbacks.append(callback)
        return self

    def cancel(self) -> None:
        pass


def _token(clock: FakeClock, lifetime: int, **claims: object) -> str:
    return fake_access_token(
        **{
            "sub": SIGNER,
            "wallet": WALLET,
            "clob_api_key": "trading-key",
            "exp": int(clock.now) + lifetime,
            **claims,
        }
    )


def _credentials(clock: FakeClock, lifetime: int = 900) -> BearerCredentials:
    return BearerCredentials(access_token=_token(clock, lifetime), refresh_token="refresh")


def _issued(clock: FakeClock, lifetime: int = 900, **claims: object) -> IssuedTokens:
    return IssuedTokens(
        access_token=_token(clock, lifetime, **claims),
        refresh_token="refresh",
        expires_in=lifetime,
    )


def test_renewal_is_scheduled_from_the_server_lifetime_not_the_local_clock() -> None:
    server = FakeClock()
    # The device clock runs 10 minutes fast relative to the token's ``exp``.
    local = FakeClock(server.now + 600)
    timers = RecordedTimers()
    session = SyncAuthSession(
        credentials=_credentials(server, lifetime=900),
        expires_in=900,
        refresh=lambda _: _issued(server),
        clock=local,
        timer_factory=timers,
    )

    session.start()

    assert len(timers.delays) == 1
    assert abs(timers.delays[0] - 870) < 1e-6


def test_requests_use_the_current_token_until_renewal_is_due() -> None:
    clock = FakeClock()
    calls: list[BearerCredentials] = []
    session = SyncAuthSession(
        credentials=_credentials(clock),
        expires_in=900,
        refresh=lambda current: calls.append(current) or _issued(clock),
        clock=clock,
        timer_factory=RecordedTimers(),
    )
    first = session.ready()
    assert calls == []

    clock.now += 900 - 20
    renewed = session.ready()

    assert len(calls) == 1
    assert renewed != first
    assert session.credentials == renewed


def test_concurrent_callers_share_one_renewal() -> None:
    clock = FakeClock()
    started = threading.Event()
    release = threading.Event()
    calls = 0

    def refresh(_: BearerCredentials) -> IssuedTokens:
        nonlocal calls
        calls += 1
        started.set()
        release.wait(5)
        return _issued(clock)

    session = SyncAuthSession(
        credentials=_credentials(clock),
        expires_in=900,
        refresh=refresh,
        clock=clock,
        timer_factory=RecordedTimers(),
    )
    results: list[BearerCredentials] = []
    threads = [threading.Thread(target=lambda: results.append(session.refresh())) for _ in range(4)]
    threads[0].start()
    started.wait(5)
    for thread in threads[1:]:
        thread.start()
    time.sleep(0.05)
    release.set()
    for thread in threads:
        thread.join(5)

    assert calls == 1
    assert len(results) == 4
    assert len(set(results)) == 1


def test_transient_failures_keep_the_session_and_retry_later() -> None:
    clock = FakeClock()
    timers = RecordedTimers()

    def refresh(_: BearerCredentials) -> IssuedTokens:
        raise RequestRejectedError("unavailable", status=503, retry_after=10)

    session = SyncAuthSession(
        credentials=_credentials(clock),
        expires_in=900,
        refresh=refresh,
        clock=clock,
        timer_factory=timers,
    )
    current = session.credentials

    with pytest.raises(RequestRejectedError):
        session.refresh()

    # The server asked for a longer delay than the inline backoff allows.
    assert timers.delays[-1] == 10
    assert session.ready() == current


def test_rejected_refresh_token_ends_the_session() -> None:
    clock = FakeClock()
    rejection = RequestRejectedError("rejected", status=401, code="invalid_refresh_token")
    changes: list[BearerCredentials] = []

    def refresh(_: BearerCredentials) -> IssuedTokens:
        raise rejection

    session = SyncAuthSession(
        credentials=_credentials(clock),
        expires_in=900,
        refresh=refresh,
        on_credentials_changed=changes.append,
        clock=clock,
        timer_factory=RecordedTimers(),
    )

    with pytest.raises(RequestRejectedError):
        session.refresh()

    with pytest.raises(RequestRejectedError) as error:
        session.ready()
    assert error.value is rejection
    assert changes == []


def test_a_failed_renewal_is_reported_once_per_outage() -> None:
    clock = FakeClock()
    timers = RecordedTimers()
    reports: list[PolymarketError] = []
    outcomes: list[Exception | None] = []

    def refresh(_: BearerCredentials) -> IssuedTokens:
        error = outcomes.pop(0)
        if error is not None:
            raise error
        return _issued(clock)

    def listener(error: PolymarketError) -> None:
        reports.append(error)
        raise OSError("alerting is down")

    session = SyncAuthSession(
        credentials=_credentials(clock),
        expires_in=900,
        refresh=refresh,
        on_refresh_failed=listener,
        clock=clock,
        timer_factory=timers,
    )
    # A delay longer than the inline backoff leaves each retry to the timer.
    unavailable = RequestRejectedError("unavailable", status=503, retry_after=10)

    outcomes.extend([unavailable, unavailable, None])
    with pytest.raises(RequestRejectedError):
        session.refresh()
    timers.callbacks[-1]()
    timers.callbacks[-1]()
    assert reports == [unavailable]

    # A renewal ends the outage, so the next one is reported again.
    outcomes.append(unavailable)
    timers.callbacks[-1]()
    assert reports == [unavailable, unavailable]


def test_a_renewal_that_recovers_on_retry_is_not_reported() -> None:
    clock = FakeClock()
    reports: list[PolymarketError] = []
    outcomes: list[Exception | None] = [RateLimitError("rate limited", retry_after=0), None]

    def refresh(_: BearerCredentials) -> IssuedTokens:
        error = outcomes.pop(0)
        if error is not None:
            raise error
        return _issued(clock)

    session = SyncAuthSession(
        credentials=_credentials(clock),
        expires_in=900,
        refresh=refresh,
        on_refresh_failed=reports.append,
        clock=clock,
        timer_factory=RecordedTimers(),
    )

    session.refresh()

    assert outcomes == []
    assert reports == []


def test_a_rejected_renewal_is_reported_once_and_ends_the_session() -> None:
    clock = FakeClock()
    rejection = RequestRejectedError("rejected", status=401, code="invalid_refresh_token")
    reports: list[PolymarketError] = []

    def refresh(_: BearerCredentials) -> IssuedTokens:
        raise rejection

    session = SyncAuthSession(
        credentials=_credentials(clock),
        expires_in=900,
        refresh=refresh,
        on_refresh_failed=reports.append,
        clock=clock,
        timer_factory=RecordedTimers(),
    )

    with pytest.raises(RequestRejectedError):
        session.refresh()
    with pytest.raises(RequestRejectedError):
        session.refresh()

    assert reports == [rejection]


def test_renewal_for_another_identity_ends_the_session() -> None:
    clock = FakeClock()
    session = SyncAuthSession(
        credentials=_credentials(clock),
        expires_in=900,
        refresh=lambda _: _issued(clock, sub=OTHER_SIGNER),
        clock=clock,
        timer_factory=RecordedTimers(),
    )

    with pytest.raises(UnexpectedResponseError, match="different identity"):
        session.refresh()
    with pytest.raises(UnexpectedResponseError):
        session.ready()


def test_listener_failures_are_ignored_and_listeners_may_renew_again() -> None:
    clock = FakeClock()
    seen: list[BearerCredentials] = []
    session: SyncAuthSession | None = None

    def listener(credentials: BearerCredentials) -> None:
        seen.append(credentials)
        if len(seen) == 1:
            assert session is not None
            session.refresh()
        raise OSError("disk full")

    session = SyncAuthSession(
        credentials=_credentials(clock),
        expires_in=900,
        refresh=lambda _: _issued(clock),
        on_credentials_changed=listener,
        clock=clock,
        timer_factory=RecordedTimers(),
    )

    renewed = session.refresh()

    assert len(seen) == 2
    assert session.credentials == seen[-1]
    assert renewed == seen[0]


def test_logout_renews_an_expired_token_only_to_revoke_it() -> None:
    clock = FakeClock()
    changes: list[BearerCredentials] = []
    revoked: list[str] = []
    renewal = _issued(clock)
    session = SyncAuthSession(
        credentials=_credentials(clock),
        expires_in=900,
        refresh=lambda _: renewal,
        on_credentials_changed=changes.append,
        clock=clock,
        timer_factory=RecordedTimers(),
    )
    clock.now += 1000

    session.logout(revoked.append)

    assert revoked == [renewal.access_token]
    assert changes == []
    with pytest.raises(TransportError, match="closed"):
        session.ready()


def test_logout_replays_once_after_an_expired_token_rejection() -> None:
    clock = FakeClock()
    renewal = _issued(clock)
    attempts: list[str] = []

    def revoke(access_token: str) -> None:
        attempts.append(access_token)
        if len(attempts) == 1:
            raise RequestRejectedError("expired", status=401, code="expired_access_token")

    session = SyncAuthSession(
        credentials=_credentials(clock),
        expires_in=900,
        refresh=lambda _: renewal,
        clock=clock,
        timer_factory=RecordedTimers(),
    )
    original = session.credentials.access_token

    session.logout(revoke)

    assert attempts == [original, renewal.access_token]


def test_async_concurrent_callers_share_one_renewal_and_failures_reach_listeners() -> None:
    async def run() -> tuple[int, list[BaseException]]:
        clock = FakeClock()
        calls = 0
        failures: list[BaseException] = []

        async def refresh(_: BearerCredentials) -> IssuedTokens:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.01)
            if calls > 1:
                raise RequestRejectedError("rejected", status=401, code="invalid_refresh_token")
            return _issued(clock)

        reported: list[PolymarketError] = []

        async def report(error: PolymarketError) -> None:
            reported.append(error)

        session = AsyncAuthSession(
            credentials=_credentials(clock),
            expires_in=900,
            refresh=refresh,
            on_refresh_failed=report,
            clock=clock,
        )
        session.on_failure(failures.append)
        results = await asyncio.gather(*(session.refresh() for _ in range(5)))
        assert len(set(results)) == 1
        with pytest.raises(RequestRejectedError):
            await session.refresh()
        await asyncio.sleep(0)
        assert reported == failures
        session.close()
        return calls, failures

    calls, failures = asyncio.run(run())

    assert calls == 2
    assert [type(error) for error in failures] == [RequestRejectedError]


def test_a_dropped_session_stops_renewing() -> None:
    clock = FakeClock()
    timers = RecordedTimers()
    renewals: list[BearerCredentials] = []
    session = SyncAuthSession(
        credentials=_credentials(clock),
        expires_in=900,
        refresh=lambda current: renewals.append(current) or _issued(clock),
        clock=clock,
        timer_factory=timers,
    )
    session.start()

    del session
    gc.collect()
    timers.callbacks[-1]()

    assert renewals == []


def _unbound_token(clock: FakeClock, lifetime: int = 900) -> str:
    return fake_access_token(sub=SIGNER, clob_api_key="trading-key", exp=int(clock.now) + lifetime)


def _unbound_issued(clock: FakeClock, refresh_token: str = "refresh") -> IssuedTokens:
    return IssuedTokens(
        access_token=_unbound_token(clock), refresh_token=refresh_token, expires_in=900
    )


def _bound_grant(clock: FakeClock) -> AccessTokenGrant:
    return AccessTokenGrant(access_token=_token(clock, 900), expires_in=900)


def test_binding_a_wallet_waits_for_a_renewal_in_progress() -> None:
    clock = FakeClock()
    started = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def refresh(_: BearerCredentials) -> IssuedTokens:
        calls.append("refresh")
        started.set()
        release.wait(5)
        # Issued before the binding, so the renewed token carries no wallet.
        return _unbound_issued(clock)

    def upgrade(_: str) -> AccessTokenGrant:
        calls.append("upgrade")
        return _bound_grant(clock)

    session = SyncAuthSession(
        credentials=BearerCredentials(access_token=_unbound_token(clock), refresh_token="refresh"),
        expires_in=900,
        refresh=refresh,
        clock=clock,
        timer_factory=RecordedTimers(),
    )
    renewal = threading.Thread(target=session.refresh)
    renewal.start()
    started.wait(5)
    binding = threading.Thread(target=lambda: session.bind_wallet(EvmAddress(WALLET), upgrade))
    binding.start()
    time.sleep(0.05)
    release.set()
    renewal.join(5)
    binding.join(5)

    assert calls == ["refresh", "upgrade"]
    assert (session.identity.wallet or "").lower() == WALLET
    assert session.ready() == session.credentials


def test_binding_reports_a_short_lived_bound_token_before_its_renewal() -> None:
    clock = FakeClock()
    timers = RecordedTimers()
    reports: list[tuple[str, int]] = []
    renewed = IssuedTokens(access_token=_token(clock, 900), refresh_token="rotated", expires_in=900)
    session = SyncAuthSession(
        credentials=BearerCredentials(access_token=_unbound_token(clock), refresh_token="refresh"),
        expires_in=900,
        refresh=lambda _: renewed,
        on_credentials_changed=lambda credentials: reports.append(
            (credentials.refresh_token, len(timers.delays))
        ),
        clock=clock,
        timer_factory=timers,
    )
    grant = AccessTokenGrant(access_token=_token(clock, 10), expires_in=10)

    session.bind_wallet(EvmAddress(WALLET), lambda _: grant)
    timers.callbacks[-1]()

    # The bind reports before it starts the renewal timer, which fires at once.
    assert timers.delays[0] == 0
    assert reports == [("refresh", 0), ("rotated", 2)]
    assert session.credentials.refresh_token == "rotated"


def test_binding_keeps_the_retry_delay_of_a_renewal_during_its_report() -> None:
    clock = FakeClock()
    timers = RecordedTimers()
    session: SyncAuthSession | None = None

    def refresh(_: BearerCredentials) -> IssuedTokens:
        raise RequestRejectedError("unavailable", status=503, retry_after=10)

    def listener(_: BearerCredentials) -> None:
        assert session is not None
        session.refresh()

    session = SyncAuthSession(
        credentials=BearerCredentials(access_token=_unbound_token(clock), refresh_token="refresh"),
        expires_in=900,
        refresh=refresh,
        on_credentials_changed=listener,
        clock=clock,
        timer_factory=timers,
    )

    session.bind_wallet(EvmAddress(WALLET), lambda _: _bound_grant(clock))

    # The renewal that the report started keeps the delay that the server asked for.
    assert timers.delays == [10]


def test_logout_waits_for_a_renewal_in_progress() -> None:
    clock = FakeClock()
    started = threading.Event()
    release = threading.Event()
    renewed = _issued(clock)
    revoked: list[str] = []

    def refresh(_: BearerCredentials) -> IssuedTokens:
        started.set()
        release.wait(5)
        return renewed

    session = SyncAuthSession(
        credentials=_credentials(clock),
        expires_in=900,
        refresh=refresh,
        clock=clock,
        timer_factory=RecordedTimers(),
    )
    renewal = threading.Thread(target=session.refresh)
    renewal.start()
    started.wait(5)
    logout = threading.Thread(target=lambda: session.logout(revoked.append))
    logout.start()
    time.sleep(0.05)
    release.set()
    renewal.join(5)
    logout.join(5)

    assert revoked == [renewed.access_token]


def test_async_binding_and_logout_wait_for_a_renewal_in_progress() -> None:
    clock = FakeClock()
    calls: list[str] = []
    revoked: list[str] = []

    async def run() -> None:
        release = asyncio.Event()

        async def refresh(_: BearerCredentials) -> IssuedTokens:
            # The server issues the token when the request arrives, bound only if
            # the wallet was already bound.
            bound = "upgrade" in calls
            calls.append("refresh")
            await release.wait()
            return _issued(clock) if bound else _unbound_issued(clock)

        async def upgrade(_: str) -> AccessTokenGrant:
            calls.append("upgrade")
            return _bound_grant(clock)

        async def revoke(access_token: str) -> None:
            revoked.append(access_token)

        session = AsyncAuthSession(
            credentials=BearerCredentials(
                access_token=_unbound_token(clock), refresh_token="refresh"
            ),
            expires_in=900,
            refresh=refresh,
            clock=clock,
        )
        renewal = asyncio.create_task(session.refresh())
        await asyncio.sleep(0)
        binding = asyncio.create_task(session.bind_wallet(EvmAddress(WALLET), upgrade))
        await asyncio.sleep(0.01)
        release.set()
        await renewal
        await binding

        assert calls == ["refresh", "upgrade"]
        assert (session.identity.wallet or "").lower() == WALLET
        assert session.failure is None

        release.clear()
        renewal = asyncio.create_task(session.refresh())
        await asyncio.sleep(0)
        logout = asyncio.create_task(session.logout(revoke))
        await asyncio.sleep(0.01)
        release.set()
        renewed = await renewal
        await logout
        assert revoked == [renewed.access_token]

    asyncio.run(run())
