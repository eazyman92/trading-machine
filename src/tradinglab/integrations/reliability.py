"""Bounded async retries, process-local throttling and read-probed circuit breaker."""
import asyncio
from dataclasses import dataclass
import json
import logging
import math
import random
import time
from .contracts import IntegrationError


LOG = logging.getLogger('tradinglab.integrations')


def emit(event, **fields):
    # Callers pass normalized IDs/codes only. Never accept raw errors or payloads.
    allowed = {'provider', 'operation', 'client_order_id', 'attempt', 'code',
               'delay_seconds', 'circuit', 'sequence', 'state', 'latency_seconds'}
    LOG.info(json.dumps({'event': event, **{k: v for k, v in fields.items() if k in allowed}}, sort_keys=True))


@dataclass(frozen=True)
class RetryPolicy:
    attempts: int = 3
    timeout: float = 5
    base_delay: float = .25
    max_delay: float = 5
    max_elapsed: float = 20
    requests_per_second: float = 5
    failure_threshold: int = 3
    circuit_reset: float = 15

    def __post_init__(self):
        values = (self.timeout, self.base_delay, self.max_delay, self.max_elapsed,
                  self.requests_per_second, self.circuit_reset)
        if (type(self.attempts) is not int or not 1 <= self.attempts <= 10 or
                type(self.failure_threshold) is not int or self.failure_threshold < 1 or
                any(not math.isfinite(v) or v <= 0 for v in values)):
            raise ValueError('Invalid retry policy')


class Reliability:
    """One instance per provider/account and event loop. Not a distributed quota."""
    def __init__(self, provider, policy=None, *, clock=time.monotonic,
                 sleep=asyncio.sleep, jitter=random.random):
        self.provider = provider
        self.policy = policy or RetryPolicy()
        self.clock, self.sleep, self.jitter = clock, sleep, jitter
        self.failures = 0
        self.open_until = 0
        self.probing = False
        self.generation = 0
        self.next_request = 0
        self.cooldown_until = 0
        self.lock = asyncio.Lock()

    async def _throttle(self, started):
        # Serialize admission, not HTTP calls. Already waiting calls must also
        # respect a Retry-After learned from another in-flight request.
        async with self.lock:
            while True:
                delay = max(0, self.next_request - self.clock(), self.cooldown_until - self.clock())
                if self.clock() + delay - started >= self.policy.max_elapsed:
                    raise IntegrationError('retry_exhausted')
                if not delay:
                    self.next_request = self.clock() + 1 / self.policy.requests_per_second
                    return
                emit('throttled', provider=self.provider, delay_seconds=delay)
                await self.sleep(delay)

    @property
    def circuit(self):
        if self.failures < self.policy.failure_threshold:
            return 'closed'
        return 'open' if self.clock() < self.open_until else 'half_open'

    async def call(self, operation, function, *, safe=True):
        started = self.clock()
        for attempt in range(1, (self.policy.attempts if safe else 1) + 1):
            async with self.lock:
                state = self.circuit
                if state == 'open' or (state == 'half_open' and (not safe or self.probing)):
                    raise IntegrationError('circuit_open')
                probe = state == 'half_open'
                generation = self.generation
                if probe:
                    self.probing = True
            try:
                await self._throttle(started)
                if self.circuit == 'open' or (generation != self.generation and self.circuit == 'half_open'):
                    raise IntegrationError('circuit_open')
                remaining = self.policy.max_elapsed - (self.clock() - started)
                if remaining <= 0:
                    raise IntegrationError('retry_exhausted')
                result = await asyncio.wait_for(function(), min(self.policy.timeout, remaining))
            except asyncio.CancelledError:
                raise
            except (IntegrationError, asyncio.TimeoutError, TimeoutError, ConnectionError, OSError) as error:
                failure = error if isinstance(error, IntegrationError) else IntegrationError('transport_timeout')
                if failure.transient:
                    self.failures += 1
                    if self.failures >= self.policy.failure_threshold:
                        self.open_until = self.clock() + self.policy.circuit_reset
                        self.generation += 1
                emit('request_failed', provider=self.provider, operation=operation, attempt=attempt,
                     code=failure.code, circuit=self.circuit,
                     latency_seconds=max(0, self.clock() - started))
                retry_after = failure.retry_after
                if retry_after is not None:
                    if not isinstance(retry_after, (int, float)) or not math.isfinite(retry_after) or retry_after < 0:
                        raise IntegrationError('protocol_violation') from None
                    self.cooldown_until = max(self.cooldown_until, self.clock() + retry_after)
                if not safe or not failure.transient or attempt == self.policy.attempts:
                    raise failure from None
                if self.circuit == 'open':
                    raise IntegrationError('circuit_open') from None
                backoff = min(self.policy.max_delay, self.policy.base_delay * 2 ** (attempt - 1)) * self.jitter()
                wait = max(backoff, retry_after or 0)
                if self.clock() + wait - started >= self.policy.max_elapsed:
                    raise IntegrationError('retry_exhausted') from None
                emit('retry_scheduled', provider=self.provider, operation=operation, attempt=attempt,
                     delay_seconds=wait, code=failure.code)
                await self.sleep(wait)
            else:
                # An old in-flight success cannot clear newer circuit failures.
                if generation == self.generation and (probe or self.circuit == 'closed'):
                    self.failures = 0
                    self.open_until = 0
                return result
            finally:
                if probe:
                    self.probing = False
        raise IntegrationError('retry_exhausted')
