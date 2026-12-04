"""Offline provider simulator, not a broker or a trading strategy.

The HMAC envelope below belongs ONLY to this simulator. Real broker drivers must
implement the selected provider's documented signing/authentication semantics.
"""
import asyncio
from dataclasses import asdict
import hashlib
import hmac
import json
import secrets
from .contracts import IntegrationError, OrderSnapshot, UpdatePage


class PaperStream:
    def __init__(self):
        self.queue = asyncio.Queue()
        self.closed = False

    async def receive(self):
        event = await self.queue.get()
        if isinstance(event, Exception):
            raise event
        return event

    async def close(self):
        self.closed = True


class PaperTransport:
    provider = 'offline-paper'
    environment = 'paper'

    def __init__(self, account='test-account'):
        self.account = account
        self.orders = {}
        self.intents = {}
        self.events = []
        self.streams = []
        self.submit_calls = 0
        self.timeout_after_accept = False
        self.deliver_stream_events = True
        self._webhook_key = secrets.token_bytes(32)

    def publish(self, client_id, status, filled_quantity, intent_digest=None):
        previous = self.orders.get(client_id)
        broker_id = previous.broker_order_id if previous else f'paper-{len(self.orders) + 1}'
        digest = (intent_digest or (self.intents[client_id].digest() if client_id in self.intents else
                                   previous.intent_digest if previous else '0' * 64))
        event = OrderSnapshot(client_id, broker_id, status, filled_quantity, len(self.events) + 1, digest)
        self.orders[client_id] = event
        self.events.append(event)
        if self.deliver_stream_events:
            for stream in self.streams:
                if not stream.closed: stream.queue.put_nowait(event)
        return event

    async def submit_order(self, intent):
        self.submit_calls += 1
        self.intents[intent.client_order_id] = intent
        if intent.client_order_id not in self.orders:
            self.publish(intent.client_order_id, 'accepted', '0')
        if self.timeout_after_accept:
            raise TimeoutError('Simulated accepted response lost')
        return self.orders[intent.client_order_id]

    async def find_order(self, client_order_id):
        return self.orders.get(client_order_id)

    async def fetch_updates(self, after):
        return UpdatePage(tuple(self.events[after:after + 1000]), len(self.events))

    async def open_stream(self):
        stream = PaperStream()
        self.streams.append(stream)
        return stream

    def disconnect(self):
        for stream in self.streams:
            if not stream.closed:
                stream.queue.put_nowait(ConnectionError('Simulated stream drop'))

    def webhook_envelope(self, event):
        body = json.dumps(asdict(event), sort_keys=True).encode()
        signature = hmac.new(self._webhook_key, body, hashlib.sha256).hexdigest()
        return body, {'paper-signature': signature}

    def verify_webhook(self, body, headers):
        if not isinstance(body, bytes) or len(body) > 65536:
            raise IntegrationError('authentication_failed')
        signature = headers.get('paper-signature', '')
        expected = hmac.new(self._webhook_key, body, hashlib.sha256).hexdigest()
        if not isinstance(signature, str) or not hmac.compare_digest(signature, expected):
            raise IntegrationError('authentication_failed')
        try:
            return OrderSnapshot(**json.loads(body))
        except Exception:
            raise IntegrationError('protocol_violation') from None
