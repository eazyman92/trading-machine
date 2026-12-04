"""Offline paper-provider failure smoke. No CSV, credentials, or network required."""
import argparse
import asyncio
import json
import logging
import os
from pathlib import Path
import sys
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / '.local-deps')]
from tradinglab.store import Store
from tradinglab.integrations.contracts import OrderIntent
from tradinglab.integrations.journal import OrderJournal
from tradinglab.integrations.paper import PaperTransport
from tradinglab.integrations.reliability import Reliability, RetryPolicy
from tradinglab.integrations.service import IntegrationAdapter


async def check(store):
    store.migrate()
    provider = PaperTransport('smoke-' + uuid.uuid4().hex)
    journal = OrderJournal(store, provider.provider, provider.account)
    policy = RetryPolicy(requests_per_second=1000)
    adapter = IntegrationAdapter(provider, journal, Reliability(provider.provider, policy))
    assert await adapter.recover()
    provider.timeout_after_accept = True
    intent = OrderIntent('smoke-order', 'XAU_USD', 'buy', '2')
    assert (await adapter.submit(intent))['state'] == 'accepted'
    assert (await adapter.submit(intent))['state'] == 'accepted'
    provider.publish(intent.client_order_id, 'partial', '1')
    await adapter.recover()  # Repairs missed webhook/stream delivery.
    assert journal.get(intent.client_order_id)['state'] == 'partial'
    filled = provider.publish(intent.client_order_id, 'filled', '2')
    await adapter.recover()
    body, headers = provider.webhook_envelope(filled)
    await adapter.webhook(body, headers)  # Duplicate notification is harmless.
    restarted = IntegrationAdapter(provider, OrderJournal(store, provider.provider, provider.account),
                                   Reliability(provider.provider, policy))
    assert await restarted.recover()
    assert (await restarted.submit(intent))['state'] == 'filled'
    assert provider.submit_calls == 1
    print(json.dumps({'status': 'paper_integration_smoke_passed', 'network_used': False,
                      'provider_submit_calls': provider.submit_calls, 'final_state': 'filled',
                      'durable_event_cursor': journal.cursor(),
                      'database': 'postgresql' if store.pg else 'sqlite'}, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--verbose', action='store_true')
    args = parser.parse_args()
    if args.verbose: logging.basicConfig(level=logging.INFO, format='%(message)s')
    # DATABASE_URL selects PostgreSQL in Compose without printing credentials.
    url = os.environ.get('DATABASE_URL', 'sqlite:///output/integration-smoke.db')
    asyncio.run(check(Store(url)))
