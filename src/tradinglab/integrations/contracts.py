"""Provider-neutral, normalized contracts. Provider drivers own signing and mapping."""
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re
from typing import Protocol


class IntegrationError(Exception):
    """Codes are allowlisted; never carry provider bodies, headers or exception text."""
    CODES = {'authentication_failed', 'invalid_payload', 'rate_limited',
             'temporarily_unavailable', 'transport_timeout', 'protocol_violation',
             'circuit_open', 'retry_exhausted', 'not_ready', 'idempotency_conflict'}

    def __init__(self, code, retry_after=None):
        if code not in self.CODES:
            code = 'protocol_violation'
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after

    @property
    def transient(self):
        return self.code in {'rate_limited', 'temporarily_unavailable', 'transport_timeout'}


def http_error(status, retry_after=None):
    """Drivers parse Retry-After into seconds (including HTTP-date form) first."""
    code = ('authentication_failed' if status in (401, 403) else
            'rate_limited' if status == 429 else
            'transport_timeout' if status == 408 else
            'temporarily_unavailable' if 500 <= status < 600 else
            'invalid_payload' if status in (400, 422) else 'protocol_violation')
    return IntegrationError(code, retry_after)


def decimal_string(value, positive=False):
    if not isinstance(value, str) or len(value) > 64:
        raise IntegrationError('invalid_payload')
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise IntegrationError('invalid_payload') from None
    if not number.is_finite():
        raise IntegrationError('invalid_payload')
    # Bound allocation before fixed formatting and preserve all accepted digits.
    # normalize() would round under the caller's Decimal context.
    parts = number.as_tuple()
    if (not -18 <= parts.exponent <= 18 or len(parts.digits) > 37 or
            number < 0 or (positive and number == 0) or number > Decimal('1e18')):
        raise IntegrationError('invalid_payload')
    result = format(number, 'f')
    return (result.rstrip('0').rstrip('.') if '.' in result else result) if number else '0'


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,64}', value):
        raise IntegrationError('invalid_payload')
    return value


@dataclass(frozen=True)
class OrderIntent:
    client_order_id: str
    symbol: str
    side: str
    quantity: str
    order_type: str = 'market'
    limit_price: str | None = None
    time_in_force: str = 'GTC'

    def __post_init__(self):
        identifier(self.client_order_id)
        identifier(self.symbol)
        if self.side not in ('buy', 'sell') or self.order_type not in ('market', 'limit'):
            raise IntegrationError('invalid_payload')
        if self.time_in_force not in ('GTC', 'IOC', 'FOK'):
            raise IntegrationError('invalid_payload')
        if (self.order_type == 'limit') != (self.limit_price is not None):
            raise IntegrationError('invalid_payload')
        object.__setattr__(self, 'quantity', decimal_string(self.quantity, True))
        if self.limit_price is not None:
            object.__setattr__(self, 'limit_price', decimal_string(self.limit_price, True))

    def encoded(self):
        return json.dumps({'schema_version': 1, **asdict(self)}, sort_keys=True, separators=(',', ':'))

    def digest(self):
        return hashlib.sha256(self.encoded().encode()).hexdigest()


STATES = {'accepted', 'partial', 'filled', 'cancelled', 'rejected'}
TERMINAL = {'filled', 'cancelled', 'rejected'}


@dataclass(frozen=True)
class OrderSnapshot:
    client_order_id: str
    broker_order_id: str
    status: str
    filled_quantity: str
    sequence: int
    intent_digest: str

    def __post_init__(self):
        identifier(self.client_order_id)
        identifier(self.broker_order_id)
        if self.status not in STATES or type(self.sequence) is not int or self.sequence < 1:
            raise IntegrationError('protocol_violation')
        if not isinstance(self.intent_digest, str) or not re.fullmatch('[a-f0-9]{64}', self.intent_digest):
            raise IntegrationError('protocol_violation')
        object.__setattr__(self, 'filled_quantity', decimal_string(self.filled_quantity))


@dataclass(frozen=True)
class UpdatePage:
    events: tuple[OrderSnapshot, ...]
    high_water: int


class EventStream(Protocol):
    async def receive(self) -> OrderSnapshot: ...
    async def close(self) -> None: ...


class ProviderTransport(Protocol):
    """All calls must be cancellable. Sequence is account-scoped and replayable.

    Drivers authenticate every request/reconnect, normalize responses, validate
    webhook signatures/replay windows and expose complete paginated order updates.
    A submit error labelled invalid_payload/authentication_failed MUST establish
    definitive non-acceptance. Ambiguous responses use a transient/protocol error.
    Never return None for a lookup failure: None means lookup succeeded, not found.
    Snapshots' intent_digest must be calculated from the provider's observed order
    fields (symbol, side, total quantity, type, limit and TIF), never copied from
    the request without checking its response. Reject unsupported mappings.
    """
    provider: str
    account: str
    environment: str
    async def submit_order(self, intent: OrderIntent) -> OrderSnapshot: ...
    async def find_order(self, client_order_id: str) -> OrderSnapshot | None: ...
    async def fetch_updates(self, after: int) -> UpdatePage: ...
    async def open_stream(self) -> EventStream: ...
    def verify_webhook(self, body: bytes, headers: dict) -> OrderSnapshot: ...
