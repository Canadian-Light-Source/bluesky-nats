import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from bluesky.run_engine import Dispatcher
from event_model import DocumentNames
from nats.aio.client import Client
from nats.js.api import ConsumerConfig
from ormsgpack import unpackb


if TYPE_CHECKING:
    from nats.js.client import JetStreamContext


class NATSDispatcher(Dispatcher):
    def __init__(
        self,
        subject: str,
        servers: str | list[str] = "nats://localhost:4222",
        stream_name: str | None = "bluesky",
        consumer_config: ConsumerConfig | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
        deserializer: Callable = unpackb,
        **connect_options: Any,
    ):
        self._subject = subject
        self._stream_name = stream_name
        self._servers = servers if isinstance(servers, list) else [servers]
        self._connect_options = connect_options
        self._consumer_config = consumer_config

        self._deserializer = deserializer
        self._loop = loop or asyncio.get_event_loop()
        self._nc: Client | None = None
        self._js: JetStreamContext | None = None
        self._subscription = None
        self._task = None
        self._stop_loop_on_shutdown = False
        self.closed = False

        super().__init__()

    async def __aenter__(self):
        """Async context entry point."""
        await self._setup()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):  # noqa: ANN001
        """Async context exit point."""
        await self.stop()

    async def _setup(self) -> None:
        """Async context setup."""
        await self.connect()
        await self._subscribe()
        self._task = self._loop.create_task(self._poll())

    async def connect(self) -> None:
        self._nc = Client()
        await self._nc.connect(servers=self._servers, **self._connect_options)
        self._js = self._nc.jetstream()

    async def _subscribe(self) -> None:
        if self._js is None:
            msg = "Not connected; call connect() first"
            raise RuntimeError(msg)
        self._subscription = await self._js.subscribe(
            subject=self._subject,
            stream=self._stream_name,
            config=self._consumer_config,
            ordered_consumer=self._consumer_config is None,
        )

    async def _poll(self) -> None:
        if self._subscription is None:
            msg = "Not subscribed; call _subscribe() first"
            raise RuntimeError(msg)
        while True:
            try:
                msg = await self._subscription.next_msg()
                try:
                    name = msg.subject.split(".")[-1]
                    doc = self._deserializer(msg.data)
                    if name:
                        self._loop.call_soon(self.process, DocumentNames[name], doc)
                    await msg.ack()
                except Exception as e:  # noqa: BLE001
                    print(f"Error processing message: {e}")
            except asyncio.CancelledError:
                break
            except TimeoutError:
                continue
            except Exception as e:  # noqa: BLE001
                print(f"Unexpected error: {e!s}")

    @asynccontextmanager
    async def run(self) -> AsyncGenerator[Any, Any]:
        async with self:
            yield self

    def start(self) -> None:
        if self.closed:
            msg = f"This NATSDispatcher has already been started and interrupted. Create a fresh instance with {self!r}"
            raise RuntimeError(msg)
        try:
            self._stop_loop_on_shutdown = True
            setup_task = self._loop.create_task(self._setup())
            self._loop.run_until_complete(setup_task)
            self._loop.run_forever()
        except Exception as exception:
            print(f"Unexpected error in START: {exception}")
            self._loop.run_until_complete(self.stop())
            raise
        finally:
            self._loop.close()

    async def stop(self) -> None:  # noqa: C901
        """Stop the loop and close the connection gracefully."""
        # TODO(Niko Kivel): This is too complex and also doesn't really work as expected -> refactor  # noqa: TD003
        if self.closed:
            return

        if self._task is not None:
            self._task.cancel()
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except TimeoutError:
                print("Task cancellation timed out")
            except Exception as e:  # noqa: BLE001
                print(f"Error cancelling task: {e}")

        if self._subscription is not None:
            try:
                await asyncio.wait_for(self._subscription.unsubscribe(), timeout=5.0)
            except TimeoutError:
                print("Unsubscribe operation timed out")
            except Exception as e:  # noqa: BLE001
                print(f"Error unsubscribing: {e}")

        if self._nc is not None and self._nc.is_connected:
            try:
                await asyncio.wait_for(self._nc.close(), timeout=5.0)
            except TimeoutError:
                print("NATS connection close timed out")
            except Exception as e:  # noqa: BLE001
                print(f"Error closing NATS connection: {e}")

        self.closed = True
        if self._stop_loop_on_shutdown and self._loop.is_running():
            self._loop.stop()


if __name__ == "__main__":
    # Example 1: Using context manager
    async def async_main() -> None:  # noqa: D103
        async with NATSDispatcher(subject="events.>") as dispatcher:
            # Your code here
            dispatcher.subscribe(print)
            await asyncio.sleep(60)  # Run for 60 seconds as an example

    asyncio.run(async_main())

    # Example 2: Using start/stop methods
    dispatcher = NATSDispatcher(subject="events.>")
    try:
        dispatcher.start()
    finally:
        asyncio.run(dispatcher.stop())
