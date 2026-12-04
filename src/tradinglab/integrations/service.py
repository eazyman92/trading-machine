"""Paper-only orchestration. No HTTP endpoints, credentials or strategy authority."""
import asyncio
from .contracts import IntegrationError, OrderSnapshot, UpdatePage
from .reliability import Reliability, emit


class IntegrationAdapter:
    def __init__(self, transport, journal, reliability=None):
        if transport.environment != 'paper' or journal.scope != (transport.provider, transport.account):
            raise ValueError('Adapter requires matching paper provider/account scope')
        self.transport, self.journal = transport, journal
        self.io = reliability or Reliability(transport.provider)
        self.ready = False

    async def _db(self, function, *args):
        # Each journal call owns its connection/transaction entirely in one thread.
        return await asyncio.to_thread(function, *args)

    async def _lookup(self, client_id):
        snapshot = await self.io.call('find_order', lambda: self.transport.find_order(client_id))
        if snapshot is not None:
            if not isinstance(snapshot, OrderSnapshot) or snapshot.client_order_id != client_id:
                raise IntegrationError('protocol_violation')
            await self._db(self.journal.apply_snapshot, snapshot)
        return snapshot

    async def submit(self, intent):
        if not self.ready:
            raise IntegrationError('not_ready')
        created = await self._db(self.journal.reserve, intent)
        if not created:
            # Never dispatch again, including after process death before acknowledgement.
            row = await self._db(self.journal.get, intent.client_order_id)
            if row['state'] in ('submitting', 'unknown'):
                await self.recover()
            return await self._db(self.journal.get, intent.client_order_id)
        dispatched = False
        async def dispatch():
            nonlocal dispatched
            dispatched = True
            return await self.transport.submit_order(intent)
        try:
            snapshot = await self.io.call('submit_order', dispatch, safe=False)
            if not isinstance(snapshot, OrderSnapshot) or snapshot.client_order_id != intent.client_order_id:
                raise IntegrationError('protocol_violation')
            await self._db(self.journal.apply_snapshot, snapshot)
        except asyncio.CancelledError:
            await self._db(self.journal.mark, intent.client_order_id, 'unknown' if dispatched else 'not_sent')
            self.ready = False
            raise
        except Exception as error:
            failure = error if isinstance(error, IntegrationError) else IntegrationError('protocol_violation')
            definitive = failure.code in ('authentication_failed', 'invalid_payload')
            state = 'not_sent' if not dispatched else 'rejected' if definitive else 'unknown'
            await self._db(self.journal.mark, intent.client_order_id, state)
            self.ready = False
            emit('submission_uncertain' if not definitive else 'submission_rejected',
                 provider=self.transport.provider, client_order_id=intent.client_order_id, code=failure.code)
            if not definitive:
                try:
                    await self.recover()
                except IntegrationError:
                    pass  # Durable unknown state is the fallback, never fabricated success.
                row = await self._db(self.journal.get, intent.client_order_id)
                if row['state'] not in ('unknown', 'submitting', 'not_sent'):
                    return row
            raise failure from None
        return await self._db(self.journal.get, intent.client_order_id)

    async def recover(self):
        """Backfill account events, then reconcile every locally pending order."""
        self.ready = False
        try:
            for _ in range(100):
                before = await self._db(self.journal.cursor)
                page = await self.io.call('fetch_updates', lambda: self.transport.fetch_updates(before))
                if (not isinstance(page, UpdatePage) or type(page.high_water) is not int or
                        page.high_water < before or len(page.events) > 1000):
                    raise IntegrationError('protocol_violation')
                for event in page.events:
                    await self._db(self.journal.apply_event, event)
                current = await self._db(self.journal.cursor)
                if current == page.high_water:
                    break
                if current <= before or current > page.high_water:
                    raise IntegrationError('protocol_violation')
            else:
                raise IntegrationError('retry_exhausted')
            unresolved = False
            for row in await self._db(self.journal.unresolved):
                snapshot = await self._lookup(row['client_id'])
                if snapshot is None:
                    await self._db(self.journal.mark, row['client_id'], 'unknown')
                    unresolved = True
            self.ready = not unresolved
            emit('reconciled', provider=self.transport.provider, sequence=await self._db(self.journal.cursor),
                 state='ready' if self.ready else 'unknown_orders')
            return self.ready
        except asyncio.CancelledError:
            raise
        except Exception as error:
            failure = error if isinstance(error, IntegrationError) else IntegrationError('protocol_violation')
            emit('recovery_failed', provider=self.transport.provider, code=failure.code, circuit=self.io.circuit)
            raise failure from None

    async def webhook(self, body, headers):
        """Provider must verify authenticity and replay window before normalization."""
        try:
            event = self.transport.verify_webhook(body, headers)
        except Exception as error:
            self.ready = False
            failure = error if isinstance(error, IntegrationError) else IntegrationError('authentication_failed')
            emit('webhook_rejected', provider=self.transport.provider, code=failure.code)
            raise failure from None
        try:
            await self._db(self.journal.apply_event, event)
        except Exception as error:
            self.ready = False
            failure = error if isinstance(error, IntegrationError) else IntegrationError('authentication_failed')
            emit('webhook_rejected', provider=self.transport.provider, code=failure.code)
            # A verified sequence gap can trigger authoritative backfill. Unverified
            # bodies above never drive provider calls or alter the checkpoint.
            cursor = await self._db(self.journal.cursor)
            if isinstance(event, OrderSnapshot) and event.sequence > cursor + 1:
                await self.recover()
                return
            raise failure from None

    async def run(self, stop, *, poll_interval=10, reconnect_limit=5):
        """Maintain a cancellable stream; periodic REST backfill repairs missed webhooks.

        Finite reconnect budget: raises when exhausted, letting a supervisor alert/restart.
        Transport.receive must tolerate cancellation on polling/stop boundaries.
        """
        if poll_interval <= 0 or reconnect_limit < 1:
            raise ValueError('Invalid recovery bounds')
        attempts = 0
        while not stop.is_set():
            stream = None
            try:
                stream = await self.io.call('open_stream', self.transport.open_stream)
                await self.recover()
                next_poll = self.io.clock() + poll_interval
                while not stop.is_set():
                    receive = asyncio.create_task(stream.receive())
                    stopping = asyncio.create_task(stop.wait())
                    try:
                        done, _ = await asyncio.wait((receive, stopping),
                            timeout=max(0, next_poll - self.io.clock()), return_when=asyncio.FIRST_COMPLETED)
                        if stopping in done:
                            break
                        if receive in done:
                            event = receive.result()
                            try:
                                await self._db(self.journal.apply_event, event)
                            except IntegrationError:
                                await self.recover()
                        if self.io.clock() >= next_poll:
                            await self.recover()
                            next_poll = self.io.clock() + poll_interval
                    finally:
                        for task in (receive, stopping):
                            if not task.done(): task.cancel()
                        await asyncio.gather(receive, stopping, return_exceptions=True)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self.ready = False
                failure = error if isinstance(error, IntegrationError) else IntegrationError('temporarily_unavailable')
                attempts += 1
                emit('stream_disconnected', provider=self.transport.provider, attempt=attempts, code=failure.code)
                if failure.code in ('authentication_failed', 'invalid_payload') or attempts >= reconnect_limit:
                    raise failure from None
                delay = max(min(self.io.policy.max_delay, self.io.policy.base_delay * 2 ** (attempts - 1)) * self.io.jitter(),
                            max(0, self.io.open_until - self.io.clock()))
                try:
                    await asyncio.wait_for(stop.wait(), delay)
                except (asyncio.TimeoutError, TimeoutError):
                    pass
            finally:
                self.ready = False
                if stream is not None:
                    try:
                        await asyncio.wait_for(stream.close(), self.io.policy.timeout)
                    except Exception:
                        emit('stream_close_failed', provider=self.transport.provider, code='temporarily_unavailable')
