"""Handle pub-sub style events.

Both properties and actions can emit events that may be observed. This module handles
all the pub-sub messaging in LabThings.
"""

import logging
import warnings
from collections.abc import AsyncGenerator
from typing import Any, Literal
from weakref import WeakSet

import anyio
from anyio.streams.memory import MemoryObjectSendStream
from pydantic.dataclasses import dataclass

from labthings_fastapi.exceptions import MessageDroppedWarning

LOGGER = logging.getLogger(__name__)


@dataclass
class Message:
    """A pub-sub event message.

    This is the message that is sent when a property or action generates
    an event.

    This is a pydantic dataclass, so we validate the message. This might
    change in the future for performance reasons.

    :param thing: The name of the Thing generating the event.
    :param affordance: The name of the affordance generating the event.
    :param message_type: The kind of message this is. Usually, this will
        correspond to the affordance from which the event originates.
    :param payload: Data specific to the event (e.g. property value, action status).
    """

    thing: str
    affordance: str
    message_type: Literal["property", "action", "stream", "error"]
    payload: Any


class MessageBroker:
    r"""A class that relays pub/sub messages.

    This class takes care of relaying messages to streams that have subscribed to them.
    It does not format messages or handle any details of e.g. websocket protocol.

    Subscriptions require an `ObjectSendStream[Message]` and each time a `Message`
    matching the subscription parameters (``thing`` and ``affordance``) is published,
    it will be sent on that stream.

    The broker does not validate thing or affordance names: that's up to the code
    calling `MessageBroker.subscribe`\ .
    """

    def __init__(self) -> None:
        """Initialise the message broker."""
        # Note that we use a weak set below, so that when a websocket disconnects,
        # its stream is removed automatically.
        self._subscriptions: dict[
            str, dict[str, WeakSet[MemoryObjectSendStream[Message]]]
        ] = {}

    async def subscribe(
        self, thing: str, affordance: str, stream: MemoryObjectSendStream[Message]
    ) -> None:
        """Subscribe to messages from a particular affordance.

        Note that this method must be called from the event loop, as the message
        broker is deliberately not thread safe.

        :param thing: The name of the `.Thing` being subscribed to.
        :param affordance: The name of the affordance being subscribed to.
        :param stream: A stream to send the messages to.
        :raises TypeError: if the `thing` or `affordance` argument is not a string.
        """
        if not isinstance(thing, str):
            raise TypeError(f"`thing` must be a string, not '{thing}'.")
        if not isinstance(affordance, str):
            raise TypeError(f"`affordance` must be a string, not '{affordance}'.")
        affordances = self._subscriptions.setdefault(thing, {})
        streams = affordances.setdefault(affordance, WeakSet())
        streams.add(stream)

    async def messages_for_affordance(
        self,
        thing: str,
        affordance: str,
        max_buffer_size: int = 1,
    ) -> AsyncGenerator[Message, None]:
        """Yield messages from one affordance as an async generator.

        Note that there's no timeout: standard `anyio` commands may be used to do that.

        :param thing: The name of the `.Thing` being subscribed to.
        :param affordance: The name of the affordance being subscribed to.
        :param max_buffer_size: The buffer size of the underlying streams.
            The default will buffer up to one message.
        :yield: messages from the specified affordance.
        """
        send, recv = anyio.create_memory_object_stream[Message](
            max_buffer_size=max_buffer_size,
        )
        await self.subscribe(thing, affordance, send)
        async for message in recv:
            yield message
        # The stream isn't explicitly closed because it will now be discarded: the
        # broker doesn't hold a strong reference.

    async def next_message(self, thing: str, affordance: str) -> Message:
        """Get the next message from a particular affordance.

        Note that there's no timeout: standard `anyio` commands may be used to do that.

        :param thing: The name of the `.Thing` being subscribed to.
        :param affordance: The name of the affordance being subscribed to.
        :return: the next message from the specified affordance.
        :raises GeneratorExit: if the stream closes before a message is received.
        """
        # Note: the for loop below will do at most one iteration.
        async for message in self.messages_for_affordance(thing, affordance):
            return message
        raise GeneratorExit("The message stream closed before anything was received.")

    async def unsubscribe(
        self, thing: str, affordance: str, stream: MemoryObjectSendStream[Message]
    ) -> None:
        """Unsubscribe a stream from messages from a particular affordance.

        This function is often not necessary: streams will be unsubscribed automatically
        if they are closed or finalised. As the message broker only keeps a weak
        reference to the stream, that means it will be finalised and unsubscribed
        when the code that created it goes out of scope.

        :param thing: The name of the `.Thing` being unsubscribed from.
        :param affordance: The name of the affordance being unsubscribed from.
        :param stream: The stream to unsubscribe.
        :raises KeyError: if there is no such subscription.
        :raises TypeError: if the `thing` or `affordance` argument is not a string.
        """
        if not isinstance(thing, str):
            raise TypeError(f"`thing` must be a string, not '{thing}'.")
        if not isinstance(affordance, str):
            raise TypeError(f"`affordance` must be a string, not '{affordance}'.")
        try:
            self._subscriptions[thing][affordance].remove(stream)
        except KeyError as e:
            raise e

    async def publish(self, message: Message) -> None:
        """Publish a message.

        This async method will relay the message to any subscriber streams.

        :param message: the message to send.
        """
        try:
            subscriptions = self._subscriptions[message.thing][message.affordance]
        except KeyError:
            return  # No subscribers for this thing.
        subscriptions_to_remove = set()
        for stream in subscriptions:
            try:
                stream.send_nowait(message)
            except (anyio.ClosedResourceError, anyio.BrokenResourceError):
                # Streams that have been closed will be automatically unsubscribed.
                # They can't be reopened, so they won't be reused.
                subscriptions_to_remove.add(stream)
            except anyio.WouldBlock:
                msg = f"Could not pass notification to {stream} as it was full."
                if message.message_type == "stream":
                    # It's expected that streams might drop messages, so we
                    # only log this at debug level.
                    LOGGER.debug(msg)
                else:
                    LOGGER.warning(msg)
                    warnings.warn(MessageDroppedWarning(msg), stacklevel=1)
        for stream in subscriptions_to_remove:
            # discard rather than remove, so that if the stream has been finalised
            # since it was closed, we don't get an error.
            subscriptions.discard(stream)

    async def close_streams(self) -> None:
        """Close all streams that are subscribed to receive messages.

        This should be called when the server shuts down.
        """
        # We use a task group so we shut down all streams concurrently, rather
        # than waiting for each one to close.
        async with anyio.create_task_group() as tg:
            for thing_subs in self._subscriptions.values():
                for subs in thing_subs.values():
                    for stream in subs:
                        tg.start_soon(stream.aclose)

    async def close_streams_for_affordance(self, thing: str, affordance: str) -> int:
        """Close all streams subscribed to a particular affordance.

        This may be called to signal that a stream has stopped.

        :param thing: the Thing name.
        :param affordance: the affordance name.
        :return: the number of streams that were closed.
        """
        try:
            streams = self._subscriptions[thing][affordance]
        except KeyError:
            return 0  # If there are no streams, ignore it.
        async with anyio.create_task_group() as tg:
            n = len(streams)
            for stream in streams:
                tg.start_soon(stream.aclose)
        return n
