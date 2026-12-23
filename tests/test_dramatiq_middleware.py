"""Run actual workers against an in-memory broker with the product middleware."""

import dramatiq
import pytest
from dramatiq.brokers.stub import StubBroker
from dramatiq.middleware import AgeLimit, AsyncIO, Prometheus, Retries, TimeLimit

import rediscfg


def test_broker_has_one_copy_of_each_middleware_and_async_support():
    stack = rediscfg.broker.middleware
    classes = [type(item) for item in stack]
    assert len(classes) == len(set(classes))
    assert AsyncIO in classes
    assert next(item for item in stack if isinstance(item, Retries)).max_retries == 0
    assert next(item for item in stack if isinstance(item, AgeLimit)).max_age == 300_000
    assert next(item for item in stack if isinstance(item, TimeLimit)).time_limit == 600_000


@pytest.fixture
def worker_broker():
    # Prometheus needs the CLI's process setup; it does not change delivery.
    broker = StubBroker(middleware=[
        item for item in rediscfg.build_broker_middleware() if not isinstance(item, Prometheus)
    ])
    worker = dramatiq.Worker(broker, worker_timeout=50, worker_threads=1)
    worker.start()
    try:
        yield broker
    finally:
        worker.stop()
        broker.close()


@pytest.mark.parametrize("override,expected_attempts", [(None, 1), (2, 3)])
def test_failure_respects_default_and_actor_retry_policies(worker_broker, override, expected_attempts):
    attempts = []
    options = {} if override is None else {"max_retries": override}

    @dramatiq.actor(broker=worker_broker, min_backoff=1, max_backoff=1, **options)
    async def failing_actor():
        attempts.append(1)
        raise RuntimeError("synthetic failure")

    failing_actor.send()
    worker_broker.join(failing_actor.queue_name, timeout=10_000)
    assert len(attempts) == expected_attempts
