import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import pytest

from tradinglab.store import Store
from tradinglab.integrations.contracts import IntegrationError, OrderIntent, OrderSnapshot, UpdatePage, http_error, decimal_string
from tradinglab.integrations.journal import OrderJournal
from tradinglab.integrations.paper import PaperTransport
from tradinglab.integrations.reliability import Reliability, RetryPolicy
from tradinglab.integrations.service import IntegrationAdapter


class Clock:
    def __init__(self):
        self.now = 0
        self.waits = []
    def __call__(self): return self.now
    async def sleep(self, delay):
        self.waits.append(delay)
        self.now += delay
        await asyncio.sleep(0)


def reliable(provider='offline-paper', **settings):
    clock = Clock()
    policy = RetryPolicy(requests_per_second=10000, **settings)
    io = Reliability(provider, policy, clock=clock, sleep=clock.sleep, jitter=lambda: 1)
    return io, clock


@pytest.fixture
def setup(tmp_path):
    store = Store('sqlite:///' + str(tmp_path / 'orders.db'))
    store.migrate()
    provider = PaperTransport()
    journal = OrderJournal(store, provider.provider, provider.account)
    io, clock = reliable()
    return store, provider, journal, IntegrationAdapter(provider, journal, io), clock


def test_retry_after_auth_and_secret_free_logs(caplog):
    async def check():
        io, clock = reliable(failure_threshold=5)
        calls = 0
        async def request():
            nonlocal calls
            calls += 1
            if calls == 1: raise http_error(429, retry_after=2)
            return 'ok'
        assert await io.call('find_order', request) == 'ok'
        assert clock.now >= 2 and calls == 2
        async def auth(): raise http_error(401)
        with pytest.raises(IntegrationError, match='authentication_failed'):
            await io.call('find_order', auth)
        calls = 0
        async def secret():
            nonlocal calls
            calls += 1
            raise ConnectionError('Authorization: Bearer VERY_SECRET')
        with pytest.raises(IntegrationError):
            await io.call('find_order', secret)
        assert calls == 3
    with caplog.at_level('INFO', logger='tradinglab.integrations'):
        asyncio.run(check())
    assert 'VERY_SECRET' not in caplog.text and 'Authorization' not in caplog.text
    assert 'retry_scheduled' in caplog.text
    for record in caplog.records:
        assert 'event' in json.loads(record.message)


def test_circuit_blocks_writes_and_read_probe_recovers():
    async def check():
        io, clock = reliable(failure_threshold=2, circuit_reset=3)
        calls = 0
        async def fail():
            nonlocal calls
            calls += 1
            raise http_error(503)
        with pytest.raises(IntegrationError, match='circuit_open'):
            await io.call('find_order', fail)
        assert calls == 2 and io.circuit == 'open'
        with pytest.raises(IntegrationError, match='circuit_open'):
            await io.call('submit_order', fail, safe=False)
        clock.now += 3
        with pytest.raises(IntegrationError, match='circuit_open'):
            await io.call('submit_order', fail, safe=False)
        async def good(): return 'ok'
        assert await io.call('find_order', good) == 'ok'
        assert io.circuit == 'closed'
    asyncio.run(check())


def test_retry_deadline_does_not_ignore_long_retry_after():
    async def check():
        io, clock = reliable(max_elapsed=2)
        calls = 0
        async def limited():
            nonlocal calls
            calls += 1
            raise http_error(429, 100)
        with pytest.raises(IntegrationError, match='retry_exhausted'):
            await io.call('find_order', limited)
        assert calls == 1 and clock.now == 0
        with pytest.raises(IntegrationError, match='retry_exhausted'):
            await io.call('find_order', limited)
        assert calls == 1
    asyncio.run(check())


def test_concurrent_throttling_reserves_separate_slots():
    async def check():
        clock = Clock()
        io = Reliability('paper', RetryPolicy(requests_per_second=2), clock=clock,
                         sleep=clock.sleep, jitter=lambda: 1)
        async def good(): return True
        await asyncio.gather(*(io.call('find_order', good) for _ in range(4)))
        assert clock.now >= 1.5
    asyncio.run(check())


@pytest.mark.parametrize('changes', [dict(quantity='NaN'), dict(quantity='0'), dict(quantity=1.0),
    dict(side='BUY'), dict(order_type='limit'), dict(limit_price='1'), dict(client_order_id='bad token')])
def test_invalid_intents_rejected(changes):
    fields = dict(client_order_id='intent-1', symbol='XAU_USD', side='buy', quantity='1')
    fields.update(changes)
    with pytest.raises(IntegrationError): OrderIntent(**fields)


def test_duplicate_concurrent_and_changed_payload(setup):
    _, provider, journal, adapter, _ = setup
    intent = OrderIntent('intent-1', 'XAU_USD', 'buy', '1.00')
    async def check():
        assert await adapter.recover()
        first, second = await asyncio.gather(adapter.submit(intent), adapter.submit(intent))
        assert first['state'] == second['state'] == 'accepted'
        assert provider.submit_calls == 1
        assert (await adapter.submit(replace(intent, quantity='1')))['state'] == 'accepted'
        with pytest.raises(IntegrationError, match='idempotency_conflict'):
            await adapter.submit(replace(intent, quantity='2'))
    asyncio.run(check())
    assert journal.get('intent-1')['state'] == 'accepted'


def test_database_reservation_is_atomic_and_account_scoped(setup):
    store, _, journal, _, _ = setup
    intent = OrderIntent('atomic', 'XAU_USD', 'buy', '1')
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(lambda _: journal.reserve(intent), range(8))) == 1
    other = OrderJournal(store, journal.scope[0], 'other-account')
    assert other.reserve(intent) and other.get('atomic')['state'] == 'submitting'


def test_accept_then_timeout_reconciles_without_resubmission(setup):
    _, provider, journal, adapter, _ = setup
    provider.timeout_after_accept = True
    intent = OrderIntent('lost-ack', 'XAU_USD', 'buy', '1')
    async def check():
        await adapter.recover()
        assert (await adapter.submit(intent))['state'] == 'accepted'
        assert (await adapter.submit(intent))['state'] == 'accepted'
    asyncio.run(check())
    assert provider.submit_calls == 1 and journal.cursor() == 1


def test_crash_after_reservation_and_restart_never_resubmits(setup):
    store, provider, journal, _, _ = setup
    intent = OrderIntent('crash', 'XAU_USD', 'buy', '1')
    journal.reserve(intent)  # Could have crashed before or after provider acceptance.
    fresh = OrderJournal(store, provider.provider, provider.account)
    io, _ = reliable()
    adapter = IntegrationAdapter(provider, fresh, io)
    async def check():
        assert not await adapter.recover()  # Not-found does NOT prove non-acceptance.
        assert fresh.get('crash')['state'] == 'unknown'
        with pytest.raises(IntegrationError, match='not_ready'):
            await adapter.submit(intent)
        provider.publish('crash', 'accepted', '0', intent_digest=intent.digest())
        assert await adapter.recover()
        assert (await adapter.submit(intent))['state'] == 'accepted'
    asyncio.run(check())
    assert provider.submit_calls == 0


def test_partial_duplicate_stale_terminal_and_transactional_cursor(setup):
    _, provider, journal, adapter, _ = setup
    async def check():
        await adapter.recover()
        await adapter.submit(OrderIntent('fills', 'XAU_USD', 'buy', '2'))
        await adapter.recover()
        partial = provider.publish('fills', 'partial', '1')
        body, headers = provider.webhook_envelope(partial)
        await adapter.webhook(body, headers)
        await adapter.webhook(body, headers)
        filled = provider.publish('fills', 'filled', '2')
        await adapter.recover()  # Missed webhook is backfilled.
        assert journal.get('fills')['state'] == 'filled'
        journal.apply_snapshot(partial)  # Late prior state cannot regress a fill.
        assert journal.get('fills')['state'] == 'filled'
        with pytest.raises(IntegrationError, match='protocol_violation'):
            journal.apply_event(replace(filled, sequence=4, status='accepted', filled_quantity='0'))
        assert journal.cursor() == 3  # Invalid event never advances checkpoint.
        with pytest.raises(IntegrationError, match='authentication_failed'):
            await adapter.webhook(body, {'paper-signature': 'forged'})
    asyncio.run(check())


def test_gap_detected_then_backfilled(setup):
    _, provider, journal, adapter, _ = setup
    async def check():
        await adapter.recover()
        await adapter.submit(OrderIntent('gap', 'XAU_USD', 'buy', '2'))
        await adapter.recover()
        provider.publish('gap', 'partial', '1')
        last = provider.publish('gap', 'filled', '2')
        with pytest.raises(IntegrationError, match='protocol_violation'):
            journal.apply_event(last)
        assert journal.cursor() == 1
        body, headers = provider.webhook_envelope(last)
        await adapter.webhook(body, headers)  # Verified gap automatically backfills.
        assert adapter.ready
        assert journal.cursor() == 3 and journal.get('gap')['state'] == 'filled'
    asyncio.run(check())


def test_recovery_failure_stays_degraded_and_blocks_submissions(setup):
    _, provider, _, adapter, _ = setup
    async def fail(after): raise http_error(401)
    provider.fetch_updates = fail
    async def check():
        with pytest.raises(IntegrationError, match='authentication_failed'):
            await adapter.recover()
        with pytest.raises(IntegrationError, match='not_ready'):
            await adapter.submit(OrderIntent('blocked', 'XAU_USD', 'buy', '1'))
    asyncio.run(check())
    assert provider.submit_calls == 0


def test_stream_disconnect_reconnect_and_periodic_polling(setup):
    _, provider, journal, adapter, _ = setup
    # Real monotonic time for event-loop polling; tiny bounded test intervals.
    adapter.io = Reliability(provider.provider, RetryPolicy(requests_per_second=100000,
        base_delay=.001, max_delay=.01, timeout=.2, max_elapsed=1))
    async def until(predicate):
        for _ in range(300):
            if predicate(): return
            await asyncio.sleep(.002)
        raise AssertionError('Recovery did not complete')
    async def check():
        stop = asyncio.Event()
        task = asyncio.create_task(adapter.run(stop, poll_interval=.01))
        try:
            await until(lambda: adapter.ready)
            await adapter.submit(OrderIntent('stream', 'XAU_USD', 'buy', '2'))
            provider.disconnect()
            provider.deliver_stream_events = False
            provider.publish('stream', 'partial', '1')
            await until(lambda: len(provider.streams) >= 2 and journal.get('stream')['state'] == 'partial')
            provider.publish('stream', 'filled', '2')  # No stream/webhook delivery.
            await until(lambda: journal.get('stream')['state'] == 'filled')
        finally:
            stop.set()
            await asyncio.wait_for(task, 1)
        assert not adapter.ready and all(s.closed for s in provider.streams)
    asyncio.run(check())


def test_no_live_transport_or_scope_mismatch(setup):
    _, provider, journal, _, _ = setup
    provider.environment = 'live'
    with pytest.raises(ValueError): IntegrationAdapter(provider, journal)
    provider.environment = 'paper'
    provider.account = 'wrong-account'
    with pytest.raises(ValueError): IntegrationAdapter(provider, journal)


def test_decimal_canonicalization_is_exact_and_bounded():
    number = '123456789012345678.123456789012345678'
    assert decimal_string(number) == number
    assert decimal_string('1.0000') == '1'
    for bad in ('1e-100000000', '1e100000000', '0e100000000', '0.12345678901234567890123456789'):
        with pytest.raises(IntegrationError): decimal_string(bad)


def test_old_inflight_success_does_not_close_new_circuit():
    async def check():
        io, _ = reliable(failure_threshold=1)
        started, release = asyncio.Event(), asyncio.Event()
        async def slow():
            started.set()
            await release.wait()
            return 'old-success'
        pending = asyncio.create_task(io.call('find_order', slow))
        await started.wait()
        async def fail(): raise http_error(503)
        with pytest.raises(IntegrationError): await io.call('fetch_updates', fail)
        release.set()
        assert await pending == 'old-success'
        assert io.circuit == 'open'
        with pytest.raises(IntegrationError, match='circuit_open'):
            await io.call('submit_order', slow, safe=False)
    asyncio.run(check())


def test_only_one_half_open_probe_and_cancel_releases_probe():
    async def check():
        io, clock = reliable(failure_threshold=1, circuit_reset=1)
        async def fail(): raise http_error(503)
        with pytest.raises(IntegrationError): await io.call('find_order', fail)
        clock.now += 1
        started, release = asyncio.Event(), asyncio.Event()
        async def slow():
            started.set()
            await release.wait()
        pending = asyncio.create_task(io.call('find_order', slow))
        await started.wait()
        with pytest.raises(IntegrationError, match='circuit_open'):
            await io.call('find_order', slow)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError): await pending
        assert not io.probing
        async def good(): return True
        assert await io.call('find_order', good)
    asyncio.run(check())


def test_known_not_sent_circuit_rejection_can_be_retried_safely(setup):
    _, provider, journal, adapter, clock = setup
    intent = OrderIntent('preflight', 'XAU_USD', 'buy', '1')
    async def check():
        await adapter.recover()
        adapter.io.failures = adapter.io.policy.failure_threshold
        adapter.io.open_until = clock.now + 10
        with pytest.raises(IntegrationError, match='circuit_open'): await adapter.submit(intent)
        assert provider.submit_calls == 0 and journal.get('preflight')['state'] == 'not_sent'
        clock.now += 10
        assert await adapter.recover()
        assert (await adapter.submit(intent))['state'] == 'accepted'
        assert provider.submit_calls == 1
    asyncio.run(check())


def test_mismatched_provider_order_remains_unknown(setup):
    _, provider, journal, adapter, _ = setup
    real_submit = provider.submit_order
    async def wrong(intent):
        snapshot = await real_submit(intent)
        bad = replace(snapshot, intent_digest=replace(intent, symbol='WRONG_SYMBOL').digest())
        provider.orders[intent.client_order_id] = bad
        provider.events[-1] = bad
        return bad
    provider.submit_order = wrong
    async def check():
        await adapter.recover()
        with pytest.raises(IntegrationError, match='protocol_violation'):
            await adapter.submit(OrderIntent('mismatch', 'XAU_USD', 'buy', '1'))
        assert journal.get('mismatch')['state'] == 'unknown' and not adapter.ready
        assert journal.cursor() == 0
    asyncio.run(check())


def test_cancel_after_provider_acceptance_persists_unknown(setup):
    _, provider, journal, adapter, _ = setup
    accepted = asyncio.Event()
    real_submit = provider.submit_order
    async def hang(intent):
        await real_submit(intent)
        accepted.set()
        await asyncio.Event().wait()
    provider.submit_order = hang
    async def check():
        await adapter.recover()
        task = asyncio.create_task(adapter.submit(OrderIntent('cancelled-call', 'XAU_USD', 'buy', '1')))
        await accepted.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError): await task
        assert journal.get('cancelled-call')['state'] == 'unknown'
        assert await adapter.recover()
        assert journal.get('cancelled-call')['state'] == 'accepted'
        assert provider.submit_calls == 1
    asyncio.run(check())


@pytest.mark.parametrize('value', [-1, float('nan'), 'secret-header'])
def test_malformed_retry_after_is_terminal_protocol_error(value):
    async def check():
        io, _ = reliable()
        async def limited(): raise http_error(429, value)
        with pytest.raises(IntegrationError, match='protocol_violation'):
            await io.call('fetch_updates', limited)
    asyncio.run(check())
