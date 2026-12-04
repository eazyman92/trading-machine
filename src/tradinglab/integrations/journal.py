"""Durable idempotency and monotonic order snapshots, separate from research jobs."""
from dataclasses import asdict
from decimal import Decimal
import json
import time
from .contracts import IntegrationError, OrderIntent, OrderSnapshot, TERMINAL, identifier


class OrderJournal:
    def __init__(self, store, provider, account):
        self.store = store
        self.scope = (identifier(provider), identifier(account))
        with store.connection() as conn:
            store.sql(conn, 'INSERT INTO integration_cursors(provider,account,sequence) VALUES (?,?,0) '
                      'ON CONFLICT(provider,account) DO NOTHING', self.scope)

    def _row(self, conn, client_id, lock=False):
        query = 'SELECT * FROM integration_orders WHERE provider=? AND account=? AND client_id=?'
        if lock and self.store.pg:
            query += ' FOR UPDATE'
        return self.store.sql(conn, query, (*self.scope, client_id)).fetchone()

    def get(self, client_id):
        with self.store.connection() as conn:
            row = self._row(conn, client_id)
            return dict(row) if row else None

    def reserve(self, intent: OrderIntent):
        """Only the INSERT winner may send. Crash recovery never guesses non-acceptance."""
        with self.store.connection() as conn:
            inserted = self.store.sql(conn, 'INSERT INTO integration_orders '
                '(provider,account,client_id,intent,digest,state,updated_at) VALUES (?,?,?,?,?,?,?) '
                'ON CONFLICT(provider,account,client_id) DO NOTHING',
                (*self.scope, intent.client_order_id, intent.encoded(), intent.digest(), 'submitting', time.time()))
            row = self._row(conn, intent.client_order_id)
            if row['digest'] != intent.digest():
                raise IntegrationError('idempotency_conflict')
            if inserted.rowcount == 1:
                return True
            # Retry only when prior execution proved transport was never invoked.
            claimed = self.store.sql(conn, 'UPDATE integration_orders SET state=?,updated_at=? '
                "WHERE provider=? AND account=? AND client_id=? AND state='not_sent'",
                ('submitting', time.time(), *self.scope, intent.client_order_id))
            return claimed.rowcount == 1

    def unresolved(self):
        with self.store.connection() as conn:
            return [dict(r) for r in self.store.sql(conn, 'SELECT * FROM integration_orders '
                "WHERE provider=? AND account=? AND state IN ('submitting','unknown','accepted','partial')",
                self.scope).fetchall()]

    def mark(self, client_id, state):
        if state not in ('not_sent', 'unknown', 'rejected'):
            raise ValueError('Invalid local transition')
        with self.store.connection() as conn:
            self.store.sql(conn, 'UPDATE integration_orders SET state=?,updated_at=? '
                "WHERE provider=? AND account=? AND client_id=? AND state IN ('submitting','unknown')",
                (state, time.time(), *self.scope, client_id))

    def _apply(self, conn, event: OrderSnapshot):
        row = self._row(conn, event.client_order_id, lock=True)
        if row is None:
            # Account stream may include orders placed outside this application.
            return
        encoded = json.dumps(asdict(event), sort_keys=True)
        if event.sequence <= row['sequence']:
            if event.sequence == row['sequence'] and encoded != row['snapshot']:
                raise IntegrationError('protocol_violation')
            return
        intent = json.loads(row['intent'])
        if event.intent_digest != row['digest']:
            raise IntegrationError('protocol_violation')
        filled, requested = Decimal(event.filled_quantity), Decimal(intent['quantity'])
        if filled > requested or (event.status == 'filled' and filled != requested):
            raise IntegrationError('protocol_violation')
        if ((event.status in ('accepted', 'rejected') and filled != 0) or
                (event.status == 'partial' and not 0 < filled < requested)):
            raise IntegrationError('protocol_violation')
        previous = json.loads(row['snapshot']) if row['snapshot'] else None
        if (row['state'] in TERMINAL and event.status != row['state']) or (
                row['state'] == 'partial' and event.status == 'accepted'):
            raise IntegrationError('protocol_violation')
        if previous and (filled < Decimal(previous['filled_quantity']) or
                         previous['broker_order_id'] != event.broker_order_id):
            raise IntegrationError('protocol_violation')
        if previous and row['state'] in TERMINAL and filled != Decimal(previous['filled_quantity']):
            raise IntegrationError('protocol_violation')
        self.store.sql(conn, 'UPDATE integration_orders SET state=?,snapshot=?,sequence=?,updated_at=? '
            'WHERE provider=? AND account=? AND client_id=?',
            (event.status, encoded, event.sequence, time.time(), *self.scope, event.client_order_id))

    def apply_snapshot(self, event):
        with self.store.connection() as conn:
            if not self.store.pg: conn.execute('BEGIN IMMEDIATE')
            self._apply(conn, event)

    def cursor(self):
        with self.store.connection() as conn:
            return self.store.sql(conn, 'SELECT sequence FROM integration_cursors WHERE provider=? AND account=?',
                                  self.scope).fetchone()['sequence']

    def apply_event(self, event):
        """Apply normalized state and account checkpoint in one transaction."""
        with self.store.connection() as conn:
            if not self.store.pg: conn.execute('BEGIN IMMEDIATE')
            query = 'SELECT sequence FROM integration_cursors WHERE provider=? AND account=?'
            if self.store.pg: query += ' FOR UPDATE'
            cursor = self.store.sql(conn, query, self.scope).fetchone()['sequence']
            if event.sequence <= cursor:
                return False
            if event.sequence != cursor + 1:
                raise IntegrationError('protocol_violation')
            self._apply(conn, event)
            self.store.sql(conn, 'UPDATE integration_cursors SET sequence=? WHERE provider=? AND account=?',
                           (event.sequence, *self.scope))
            return True
