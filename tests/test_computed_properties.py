"""Test computed properties in isolation."""

import argparse
import logging
from contextlib import asynccontextmanager
from typing import Any, Literal

import anyio
import pytest
from anyio.to_thread import run_sync
from httpx2 import ASGITransport, AsyncClient

import labthings_fastapi as lt
from labthings_fastapi.computed_properties import (
    ComputedProperty,
    access_wrapper,
    computed_property,
    start_watching_computed_properties,
)
from labthings_fastapi.exceptions import PropertyNotObservableError
from labthings_fastapi.message_broker import Message
from labthings_fastapi.testing import create_thing_without_server


class MyThing(lt.Thing):
    quantity: int = lt.property(default=0)
    quantity2: int = lt.property(default=0)
    selector: Literal["q1", "q2", "non_labthings", "unobservable"] = lt.property(
        default="q1"
    )

    @computed_property
    def double(self) -> int:
        return 2 * self.quantity

    @computed_property
    def quadruple(self) -> int:
        """This depends on another computed property."""
        return 2 * self.double

    @computed_property
    def selected(self) -> int:
        if self.selector == "q1":
            return self.quantity
        elif self.selector == "q2":
            return self.quantity2
        elif self.selector == "unobservable":
            return self.unobservable
        elif self.selector == "non_labthings":
            return self.non_labthings_property
        else:
            raise ValueError("invalid selector")

    @lt.property
    def unobservable(self) -> int:
        return -1

    @property
    def non_labthings_property(self) -> int:
        """An attribute that's not a LabThings property."""
        return 99


class MyBrokenThing(MyThing):
    @computed_property
    def broken(self) -> int:
        return self.unobservable


class RecursionBomb(lt.Thing):
    @computed_property
    def a(self) -> str:
        return self.b + " blah"

    @computed_property
    def b(self) -> str:
        return self.a + "blah"


@pytest.fixture
def server():
    """Return a server with a MyThing attached."""
    server = lt.ThingServer.from_things({"thing": MyThing})
    return server


@asynccontextmanager
async def async_test_client(server):
    """An async analogue of Starlette's TestClient."""
    transport = ASGITransport(app=server.app)
    async with server.lifespan(server.app):
        async with AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as aclient:
            yield aclient


@pytest.fixture
async def aclient(server):
    """Create an asynchronous test client."""
    async with async_test_client(server) as aclient:
        yield aclient


def test_access_wrapper():
    """Test the access wrapper works as expected."""
    thing = create_thing_without_server(MyThing)
    accesses: list[str] = []
    expected_accesses: list[str] = []
    wrapper = access_wrapper(thing, accesses.append)

    # Accessing an observable property should:
    # 1. call the callback, i.e. append the name
    # 2. return the value of the property
    assert wrapper.quantity == 0
    expected_accesses.append("quantity")
    assert accesses == expected_accesses

    # Check that the object and wrapper stay in sync
    thing.quantity = 1
    assert wrapper.quantity == 1
    expected_accesses.append("quantity")
    assert accesses == expected_accesses

    # Computed properties are observable and thus allowed
    assert wrapper.double == 2
    expected_accesses.append("double")
    assert accesses == expected_accesses

    # The wrapper should not allow attribute writes
    with pytest.raises(AttributeError):
        wrapper.quantity = -1

    # The wrapper should not allow attribute access to
    # anything other than observable properties
    with pytest.raises(PropertyNotObservableError):
        _ = wrapper.unobservable
    with pytest.raises(TypeError, match="is not a property"):
        _ = wrapper.non_labthings_property


def test_running_without_event_loop():
    """The computed properties should work as expected without an event loop."""
    thing = create_thing_without_server(MyThing)

    thing.quantity = 1
    assert thing.double == 2
    assert thing.quadruple == 4

    assert thing.selected == 1

    thing.selector = "q2"
    thing.quantity2 = 10
    assert thing.selected == 10

    # Check the properties used by the event loop are empty
    for name in ["double", "quadruple", "selected"]:
        prop = thing.properties[name].get_descriptor()
        assert isinstance(prop, ComputedProperty)
        assert len(prop._send_streams) == 0


async def test_running_with_event_loop(server, aclient):
    """Check that a computed property behaves as expected from Thing code.

    This checks the behaviour of a ComputedProperty when called from synchronous
    code, with an event loop running. It repeats the previous test, in the
    context of a server (i.e. with the event loop).

    Note that we use `quadruple` as one computed property depending on
    another is likely a worst case scenario for recomputation.

    `test_notifications_publish` explicitly checks that accessing a
    computed property doesn't trigger a recomputation, so that's
    not tested here.
    """
    thing = server.things["thing"]
    assert isinstance(thing, MyThing)

    send, recv = anyio.create_memory_object_stream[Message](max_buffer_size=100)
    for name in ["quantity", "double", "quadruple"]:
        await server.message_broker.subscribe("thing", name, send)

    def set_and_read():
        assert thing.quantity == 0
        assert thing.quadruple == 0
        thing.quantity = 5
        quadruple = thing.quadruple
        return quadruple

    assert await run_sync(set_and_read) == 20
    # Computed properties don't update immediately
    assert recv.statistics().current_buffer_used < 3
    # We should see all three update eventually
    with anyio.fail_after(1):
        for name, value in [("quantity", 5), ("double", 10), ("quadruple", 20)]:
            message = await recv.receive()
            assert message.thing == "thing"
            assert message.affordance == name
            assert message.payload == value
            assert message.message_type == "property"


def recompute(obj: lt.Thing, name: str) -> tuple[Any, set[str]]:
    """Recompute a computed property and output the dependencies.

    This duplicates logic that lives in `ComputedProperty._watch_for_changes`
    so we can run it in isolation to test the access wrapper. It didn't make
    sense to put this in a function, because these 4 lines of code are spread
    over a for loop in the `ComputedProperty` function, which isn't needed
    here.

    :param obj: the Thing we're working with.
    :param name: the name of the property.
    :return: the value of the property, and a set of the names of its
        dependencies.
    """
    dependencies: set[str] = set()
    wrapper = access_wrapper(obj, callback=dependencies.add)
    prop = obj.properties[name].get_descriptor()
    assert isinstance(prop, ComputedProperty)
    # This will compute the value, and populate `dependencies` via the callback
    value = prop.fget(wrapper)
    return value, dependencies


def test_dependencies():
    """Test that the right dependencies are detected when we recompute the property."""
    thing = create_thing_without_server(MyThing)

    thing.quantity = 1
    assert recompute(thing, "double") == (2, {"quantity"})
    assert recompute(thing, "quadruple") == (4, {"double"})
    thing.selector = "q1"
    assert recompute(thing, "selected") == (1, {"selector", "quantity"})

    thing.selector = "q2"
    thing.quantity2 = 10
    assert recompute(thing, "selected") == (10, {"selector", "quantity2"})


def test_unobservable():
    """Check computed properties error if they depend on unobservable quantities."""
    thing = create_thing_without_server(MyBrokenThing)
    with pytest.raises(PropertyNotObservableError):
        recompute(thing, "broken")


def test_flaky_unobservable():
    """Check we can make a computed property that only errors sometimes."""
    thing = create_thing_without_server(MyThing)
    thing.selector = "q1"
    recompute(thing, "selected")
    thing.selector = "unobservable"
    with pytest.raises(PropertyNotObservableError):
        recompute(thing, "selected")
    thing.selector = "non_labthings"
    with pytest.raises(TypeError):
        recompute(thing, "selected")


@pytest.mark.parametrize(("name", "mult"), [("double", 2), ("quadruple", 4)])
async def test_notifications_double(server, aclient, name, mult):
    """Check that we get a notification if a dependent property changes."""
    thing = server.things["thing"]
    assert isinstance(thing, MyThing)
    prop = thing.properties[name].get_descriptor()
    assert isinstance(prop, ComputedProperty)

    # This test uses `aclient` so the computed property should already have
    # been initialised.
    assert thing.quantity == 0  # the default value
    assert getattr(thing, name) == 0
    assert thing.properties[name].get() == 0

    # Subscribe to updates
    send, recv = anyio.create_memory_object_stream[Message](max_buffer_size=1)
    await server.message_broker.subscribe("thing", name, send)

    # Listen for updates and set `quantity` to trigger one
    # Note that we need a task group because we must start
    # listening before we set the property, otherwise the buffer overflows.
    # This most closely matches the way notifications will work in a
    # real server - we could also use a bigger buffer and do it sequentially,
    # which is done in the next test.
    async with anyio.create_task_group() as tg:
        handle = tg.start_soon(recv.receive)
        await run_sync(thing.properties["quantity"].set, 42)
        expected_value = 42 * mult
    message = handle.return_value

    # Check the message described the update properly
    assert message.affordance == name
    assert message.thing == "thing"
    assert message.message_type == "property"
    assert message.payload == expected_value

    # Check the computed property now has the right value
    assert getattr(thing, name) == expected_value
    assert thing.properties[name].get() == expected_value


async def test_notifications_publish(server, aclient):
    """Check that publishing a computed property recomputes it.

    This also checks that accessing a computed property does not
    publish messages.
    """
    thing = server.things["thing"]
    assert isinstance(thing, MyThing)

    # Subscribe to updates from "double"
    send, recv = anyio.create_memory_object_stream[Message](max_buffer_size=2)
    await server.message_broker.subscribe("thing", "double", send)

    # Note: we do this 3 times to make sure the messages weren't somehow
    # buffered in the stream from start-up: 3 is bigger than the buffer
    # size.
    for i in range(3):
        # Do a sneaky update (change the value of a Data Property without publishing)
        thing.__dict__["quantity"] = i + 19
        expected = 2 * (i + 19)
        # Note: accessing a computed property will recompute it, but won't
        # trigger any notifications. Those will happen only when a recomputation
        # is triggered in the event loop.
        assert thing.double == expected  # This should get a fresh value
        assert recv.statistics().current_buffer_used == 0  # No messages sent
        # Publish its value explicitly by triggering a recompute.
        await run_sync(thing.properties["double"].publish)
        message = await recv.receive()

        # Check the message described the update properly
        assert message.affordance == "double"
        assert message.thing == "thing"
        assert message.message_type == "property"
        assert message.payload == expected


async def test_notifications_selected(server, aclient):
    """Check that we get a notification if a dependent property changes."""
    thing = server.things["thing"]
    assert isinstance(thing, MyThing)

    # Subscribe to updates from "selected"
    # Note: we use a buffer size of 2 so we can call `recv.receive()` *after*
    # we trigger the update. This avoids the need to use a task group every
    # time. We test using a buffer size of 1 in test_notifications_double.
    send, recv = anyio.create_memory_object_stream[Message](max_buffer_size=2)
    await server.message_broker.subscribe("thing", "selected", send)

    # Set `quantity` to trigger a recomputation and a message
    await run_sync(thing.properties["quantity"].set, 42)
    message = await recv.receive()

    # Check the message described the update properly
    assert message.affordance == "selected"
    assert message.thing == "thing"
    assert message.message_type == "property"
    assert message.payload == 42

    # Setting `quantity2` should not trigger an update
    # because the selector is `q1`.
    await run_sync(thing.properties["quantity2"].set, 1)
    await anyio.sleep(0.05)
    with pytest.raises(anyio.WouldBlock):
        # There should be no message in the receive stream
        recv.receive_nowait()

    # Change the value of `quantity2` to guard against
    # messages sitting in the stream. This shouldn't notify,
    # because  quantity2 is not yet a dependency
    await run_sync(thing.properties["quantity2"].set, 2)
    # Now change `selector`, which should trigger a recomputation.
    await run_sync(thing.properties["selector"].set, "q2")
    message = await recv.receive()

    # Check the message described the update properly
    assert message.affordance == "selected"
    assert message.thing == "thing"
    assert message.message_type == "property"
    assert message.payload == 2

    # `quantity2` should now be a dependency, so it ought to trigger
    # an update.
    await run_sync(thing.properties["quantity2"].set, 3)
    message = await recv.receive()

    # Check the message described the update properly
    assert message.affordance == "selected"
    assert message.thing == "thing"
    assert message.message_type == "property"
    assert message.payload == 3

    # Setting `quantity` should not trigger an update any more.
    # because the selector is `q2`.
    await run_sync(thing.properties["quantity"].set, 1)
    await anyio.sleep(0.05)
    with pytest.raises(anyio.WouldBlock):
        # There should be no message in the receive stream
        recv.receive_nowait()


async def test_computedproperty_watch_for_changes_lifecycle(server):
    """Test things get set up and shut down correctly."""
    thing = server.things["thing"]
    assert isinstance(thing, MyThing)
    prop = MyThing.double
    assert isinstance(prop, ComputedProperty)

    # Before starting the event loop, there's no watching for changes, so
    # _send_streams isn't set
    assert len(prop._send_streams) == 0

    # We can use the properties, but the recompute/notification mechanism
    # isn't running (so `_send_streams` is empty).
    thing.quantity = 21
    assert thing.double == 42
    assert len(prop._send_streams) == 0

    # If we start the server/event loop, that changes:
    async with async_test_client(server):
        assert prop._send_streams[thing] is not None

    # Those properties should be reset when the event loop stops
    assert len(prop._send_streams) == 0


async def test_computedproperty_watch_for_changes_error_at_startup(server):
    """Test the behaviour if there's an error at startup in a getter."""
    thing = server.things["thing"]
    assert isinstance(thing, MyThing)
    prop = MyThing.selected
    assert isinstance(prop, ComputedProperty)

    # We select an unobservable property, so the watching coroutine will fail
    # with an error on startup.
    thing.selector = "unobservable"

    # If we start the server/event loop, it gets recomputed and errors
    with pytest.RaisesGroup(PropertyNotObservableError, flatten_subgroups=True):
        async with async_test_client(server):
            pass


async def test_computedproperty_watch_for_changes_error_after_startup(server):
    """Test a getter error that happens after startup."""
    thing = server.things["thing"]
    assert isinstance(thing, MyThing)
    prop = MyThing.selected
    assert isinstance(prop, ComputedProperty)

    # We select an unobservable property, so the watching coroutine will fail
    # with an error on startup.
    thing.selector = "q1"

    server_started = False
    selector_set = False

    # Because the error happens in an event loop task, it appears to come from
    # the `async with` statement that starts the server.
    with pytest.RaisesGroup(PropertyNotObservableError, flatten_subgroups=True):
        async with async_test_client(server):
            # The server should start OK
            assert thing.selected == thing.quantity
            server_started = True

            # This will cause `selected` to be recomputed and fail
            # NB events may currently only be published from non-event-loop threads
            await anyio.to_thread.run_sync(
                thing.properties["selector"].set, "unobservable"
            )
            selector_set = True

    # We should reach the end of the with block, the error is raised when it finishes.
    assert server_started
    assert selector_set


def test_recursion_noloop():
    """Two computed properties that depend on each other form an infinite loop.

    This would be a recursion problem even if they were just regular properties.
    This test can be safely skipped if it turns out to be slow, but it felt
    appropriate to demonstrate that it's a RecursionError even without any
    of the computed property code running (without the event loop, there should
    be no difference between this and a regular property).
    """
    thing = create_thing_without_server(RecursionBomb)
    with pytest.raises(RecursionError):
        _ = thing.a


def test_recursion_in_server():
    """Computed properties that form an infinite loop should crash the server.

    This isn't a problem that's unique to computed properties, so I don't think
    there is any need to specifically guard against it: it would be an error
    if it was just a plain `builtins.property` (see above test).
    """
    server = lt.ThingServer.from_things({"thing": RecursionBomb})
    with pytest.RaisesGroup(RecursionError, flatten_subgroups=True):
        with server.test_client():
            pass


async def test_start_watching_computed_properties(mocker):
    """Check the function to watch all computed properties on a Thing works.

    This checks that the relevant coroutine was started for each computed
    property.
    """
    thing = create_thing_without_server(MyThing)
    tg = mocker.AsyncMock()
    await start_watching_computed_properties(thing, tg)
    # There are 3 computed properties in MyThing
    assert tg.start.call_count == 3
    tg.start.assert_has_awaits(
        [
            mocker.call(
                thing.properties["double"].get_descriptor()._watch_for_changes, thing
            ),
            mocker.call(
                thing.properties["quadruple"].get_descriptor()._watch_for_changes, thing
            ),
            mocker.call(
                thing.properties["selected"].get_descriptor()._watch_for_changes, thing
            ),
        ]
    )


async def test_start_watching_computed_properties_error(mocker):
    """Check the error condition on start_watching_computed_properties.

    This should only be possible if someone creates a property that
    claims to be computed, but isn't a ComputedProperty.
    """

    class BadProp(lt.DataProperty[lt.Thing, int]):
        is_computed: bool = True

    class BadThing(lt.Thing):
        bad: int = BadProp(default=0)  # type: ignore

    thing = create_thing_without_server(BadThing)
    tg = mocker.AsyncMock()
    with pytest.raises(TypeError):
        await start_watching_computed_properties(thing, tg)


if __name__ == "__main__":
    # Allow this test file to be run manually, so we can use the Things
    # interactively in a real server. A command line flag sets whether we
    # serve or listen on websockets
    parser = argparse.ArgumentParser(description="Test out computed properties.")
    parser.add_argument("action", choices=["serve", "observe"])
    args = parser.parse_args()

    if args.action == "serve":
        logging.basicConfig(format="%(levelname)s:%(name)s:%(message)s", level="INFO")
        thing_server = lt.ThingServer.from_things({"thing": MyThing})
        thing_server.serve()
    elif args.action == "observe":
        client = lt.ThingClient.from_url("http://localhost:5000/thing/")
        with client.client.websocket("http://localhost:5000/thing/ws") as ws:
            ws.send_json(
                {
                    "messageType": "addPropertyObservation",
                    "data": {"selected": True, "double": True, "quadruple": True},
                }
            )
            while True:
                print(ws.receive_json())
    else:
        raise ValueError(f"Action must be serve or observe, got '{args}'")
