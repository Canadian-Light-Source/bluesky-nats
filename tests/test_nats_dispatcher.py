import asyncio
import sys

import pytest
from event_model import DocumentNames
from nats.aio.client import Client
from nats.aio.msg import Msg
from nats.js.api import AckPolicy, ConsumerConfig, DeliverPolicy
from ormsgpack import packb
from testcontainers.community.nats import NatsContainer

from bluesky_nats.nats_dispatcher import NATSDurableDispatcher, NATSOrderedDispatcher


@pytest.fixture(scope="module")
def nats_server():
    """Start a JetStream-enabled NATS server for integration tests."""
    if sys.platform in {"darwin", "win32"}:
        pytest.xfail("testcontainers integration is unsupported on macOS and Windows")
    with NatsContainer(jetstream=True) as container:
        yield container


def test_init_normalizes_servers_and_stores_consumer_config() -> None:
    """Normalize a single server URL and retain the supplied consumer config."""
    config = ConsumerConfig(durable_name="test-consumer")
    loop = asyncio.new_event_loop()
    dispatcher = NATSOrderedDispatcher(
        subject="events.>", servers="nats://example:4222", consumer_config=config, loop=loop
    )

    assert dispatcher._servers == ["nats://example:4222"]  # noqa: SLF001
    assert dispatcher._consumer_config is config  # noqa: SLF001
    loop.close()


@pytest.mark.asyncio
async def test_subscribe_requires_connection() -> None:
    """Reject subscriptions before a JetStream context is available."""
    dispatcher = NATSOrderedDispatcher(subject="events.>")

    with pytest.raises(RuntimeError, match="Not connected"):
        await dispatcher._subscribe()  # noqa: SLF001


@pytest.mark.parametrize(
    ("dispatcher_class", "ack_sync", "processing_error", "expected_calls"),
    [
        (NATSOrderedDispatcher, False, None, ["ack", "process"]),
        (NATSDurableDispatcher, False, None, ["process", "ack"]),
        (NATSDurableDispatcher, True, None, ["process", "ack_sync"]),
        (NATSDurableDispatcher, False, RuntimeError, ["process", "nak"]),
        (NATSDurableDispatcher, True, RuntimeError, ["process", "nak"]),
    ],
)
@pytest.mark.asyncio
async def test_poll_preserves_dispatcher_acknowledgement_behavior(
    dispatcher_class, ack_sync, processing_error, expected_calls
) -> None:
    """Separate dispatch timing from regular and confirmed acknowledgement modes."""
    calls = []

    class Message:
        subject = "events.run.start"
        data = packb({"uid": "test"})

        async def ack(self) -> None:
            calls.append("ack")

        async def ack_sync(self) -> None:
            calls.append("ack_sync")

        async def nak(self) -> None:
            calls.append("nak")

    class Subscription:
        delivered = False

        async def next_msg(self):
            if self.delivered:
                await asyncio.sleep(0)
                raise asyncio.CancelledError
            self.delivered = True
            return Message()

    if dispatcher_class is NATSDurableDispatcher:
        dispatcher = dispatcher_class(
            subject="events.>", consumer_config=ConsumerConfig(durable_name="test"), ack_sync=ack_sync
        )
    else:
        dispatcher = dispatcher_class(subject="events.>")
    dispatcher._subscription = Subscription()  # noqa: SLF001

    def process(*_args) -> None:
        calls.append("process")
        if processing_error is not None:
            raise processing_error()

    dispatcher.process = process
    await dispatcher._poll()  # noqa: SLF001

    assert calls == expected_calls


@pytest.mark.asyncio
@pytest.mark.parametrize(("ignore_exceptions", "expected"), [(True, "ack"), (False, "nak")])
async def test_durable_dispatcher_respects_bluesky_callback_exception_policy(ignore_exceptions, expected) -> None:
    """Ignored callback errors are acknowledged; propagated callback errors are NAKed."""
    calls = []

    class Message(Msg):
        def __init__(self):
            super().__init__(Client(), subject="events.run.start", data=packb({"uid": "test"}))

        async def ack(self):
            calls.append("ack")

        async def nak(self, delay=None):
            calls.append("nak")

    dispatcher = NATSDurableDispatcher(subject="events.>", consumer_config=ConsumerConfig(durable_name="test"))
    dispatcher.ignore_exceptions = ignore_exceptions

    def failing_callback(*_args):
        msg = "callback failed"
        raise ValueError(msg)

    dispatcher.subscribe(failing_callback)
    if ignore_exceptions:
        with pytest.warns(UserWarning, match="callback failed"):
            await dispatcher._handle_message(Message())  # noqa: SLF001
    else:
        with pytest.raises(ValueError, match="callback failed"):
            await dispatcher._handle_message(Message())  # noqa: SLF001
    assert calls == [expected]


@pytest.mark.asyncio
async def test_durable_dispatcher_naks_invalid_documents() -> None:
    """A deserialization failure is negatively acknowledged."""
    calls = []

    class Message(Msg):
        def __init__(self):
            super().__init__(Client(), subject="events.run.start", data=b"\xc1")

        async def nak(self, delay=None):
            calls.append("nak")

    def fail_deserialization(_data):
        msg = "invalid document"
        raise ValueError(msg)

    dispatcher = NATSDurableDispatcher(
        subject="events.>", consumer_config=ConsumerConfig(durable_name="test"), deserializer=fail_deserialization
    )
    with pytest.raises(ValueError, match="invalid document"):
        await dispatcher._handle_message(Message())  # noqa: SLF001
    assert calls == ["nak"]


@pytest.mark.asyncio
async def test_dispatcher_receives_jetstream_document(nats_server) -> None:
    """Consume a JetStream message and deliver its decoded document to subscribers."""
    bootstrap = Client()
    await bootstrap.connect(servers=nats_server.nats_uri())
    await bootstrap.jetstream().add_stream(name="dispatcher-test", subjects=["events.>"])
    await bootstrap.close()

    dispatcher = NATSOrderedDispatcher(
        subject="events.>", servers=nats_server.nats_uri(), stream_name="dispatcher-test"
    )
    received = asyncio.Queue()

    async with dispatcher.run():
        dispatcher.subscribe(lambda name, document: received.put_nowait((name, document)))
        publisher = Client()
        await publisher.connect(servers=nats_server.nats_uri())
        try:
            document = {"uid": "test"}
            await publisher.publish("events.run.start", packb(document))
            name, received_document = await asyncio.wait_for(received.get(), timeout=5.0)
        finally:
            await publisher.close()

    await asyncio.sleep(0)
    assert name == DocumentNames["start"].name
    assert received_document == document


@pytest.mark.asyncio
async def test_dispatcher_configures_durable_consumer(nats_server) -> None:
    """Create the configured durable consumer with its requested delivery policy."""
    bootstrap = Client()
    await bootstrap.connect(servers=nats_server.nats_uri())
    await bootstrap.jetstream().add_stream(name="dispatcher-durable-test", subjects=["durable.events.>"])

    dispatcher = NATSDurableDispatcher(
        subject="durable.events.>",
        servers=nats_server.nats_uri(),
        stream_name="dispatcher-durable-test",
        consumer_config=ConsumerConfig(durable_name="dispatcher-durable", deliver_policy=DeliverPolicy.NEW),
        ack_sync=True,
    )
    received = asyncio.Queue()

    try:
        async with dispatcher.run():
            dispatcher.subscribe(lambda name, document: received.put_nowait((name, document)))
            publisher = Client()
            await publisher.connect(servers=nats_server.nats_uri())
            try:
                document = {"uid": "durable-test"}
                await publisher.publish("durable.events.run.start", packb(document))
                name, received_document = await asyncio.wait_for(received.get(), timeout=5.0)
            finally:
                await publisher.close()

            async with asyncio.timeout(5.0):
                while True:
                    consumer_info = await bootstrap.jetstream().consumer_info(
                        "dispatcher-durable-test", "dispatcher-durable"
                    )
                    if consumer_info.ack_floor.stream_seq == 1:
                        break
                    await asyncio.sleep(0.01)
    finally:
        await bootstrap.close()

    assert consumer_info.config.durable_name == "dispatcher-durable"
    assert consumer_info.config.deliver_policy == DeliverPolicy.NEW.value
    assert consumer_info.config.ack_policy == AckPolicy.EXPLICIT.value
    assert name == DocumentNames["start"].name
    assert received_document == document
    assert consumer_info.num_ack_pending == 0
    assert consumer_info.ack_floor
    assert consumer_info.ack_floor.stream_seq == 1


@pytest.mark.asyncio
async def test_durable_redelivers_failure_and_reattaches(nats_server) -> None:
    """NAK failed callbacks and reattach to the same durable consumer after shutdown."""
    client = Client()
    await client.connect(servers=nats_server.nats_uri())
    js = client.jetstream()
    await js.add_stream(name="dispatcher-redelivery-test", subjects=["redelivery.events.>"])
    calls = []
    received = asyncio.Event()

    def callback(_name, doc):
        calls.append(doc["uid"])
        if len(calls) == 1:
            msg = "retry"
            raise ValueError(msg)
        received.set()

    def make_dispatcher():
        return NATSDurableDispatcher(
            subject="redelivery.events.>",
            servers=nats_server.nats_uri(),
            stream_name="dispatcher-redelivery-test",
            consumer_config=ConsumerConfig(durable_name="redelivery-test"),
            ack_sync=True,
        )

    try:
        dispatcher = make_dispatcher()
        dispatcher.ignore_exceptions = False
        dispatcher.subscribe(callback)
        async with dispatcher:
            await js.publish("redelivery.events.run.start", packb({"uid": "first"}))
            async with asyncio.timeout(5):
                await received.wait()
                while True:
                    info = await js.consumer_info("dispatcher-redelivery-test", "redelivery-test")
                    if info.ack_floor.stream_seq >= 1:
                        break
                    await asyncio.sleep(0.01)

        received.clear()
        await js.publish("redelivery.events.run.start", packb({"uid": "second"}))
        dispatcher = make_dispatcher()
        dispatcher.subscribe(callback)
        async with dispatcher:
            async with asyncio.timeout(5):
                await received.wait()
                while True:
                    info = await js.consumer_info("dispatcher-redelivery-test", "redelivery-test")
                    if info.ack_floor.stream_seq >= 2:
                        break
                    await asyncio.sleep(0.01)
    finally:
        await client.close()

    assert calls == ["first", "first", "second"]
