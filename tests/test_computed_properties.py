"""Test computed properties in isolation."""

import argparse
import logging
import time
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
from labthings_fastapi.exceptions import (
    PropertyNotObservableError,
)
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

    @computed_property
    def double_selected(self) -> int:
        return self.selected * 2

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


def observe_properties(ws, names):
    """Observe a number of properties."""
    ws.send_json(
        {
            "messageType": "addPropertyObservation",
            "data": dict.fromkeys(names, True),
        }
    )


def check_getter_log_record(name, record, err):
    """Check the log entry is as expected when `selected`'s getter fails."""
    assert record.levelname == "ERROR"
    assert record.name == "labthings_fastapi.things.thing"
    msg = record.getMessage()
    assert f"Computed property 'thing.{name}' is no longer observable" in msg
    if isinstance(err, str):
        # As useful shorthand, if we pass in a string, it's assumed to be the
        # name of a property that triggered a PropertyNotObservableError.
        err = PropertyNotObservableError(
            f"'{err}' is not observable. "
            "Only observable properties may be accessed from a "
            "computed property."
        )
    assert type(err).__name__ in msg
    exc_text = record.exc_text
    assert str(err) in exc_text
    return True


def check_we_cannot_observe(ws, name, caplog):
    """Check that a property can't be observed over a websocket."""
    observe_properties(ws, [name])
    msg = ws.receive_json()
    assert msg["error"]["status"] == "403"
    assert msg["error"]["detail"] == f"Property '{name}' is not observable."
    # This should also appear in the log
    msg = caplog.records[-1].getMessage()
    assert "Got a bad websocket message" in msg, f"Bad message: {msg}"
    assert f"'thing.{name}' is not observable" in msg, f"Bad message: {msg}"
    return True


def receive_property_updates(ws, expected_updates):
    """Check for notifications of property updates, in any order.

    This takes a dictionary of name: value and receives that number
    of websocket messages. We'll check at the end that all of the
    expected updates were received, but the order is deliberately
    not checked.
    """
    updates = {}
    for _ in range(len(expected_updates)):
        # We should get one `propertyStatus` message per property
        msg = ws.receive_json()
        assert msg["messageType"] == "propertyStatus", f"{msg} didn't match."
        updates.update(msg["data"])
    assert updates == expected_updates
    return True


def test_computedproperty_websocket(server, caplog):
    """Check we get the expected messages from computed properties.

    This tests we get updates from computed properties, including
    chained ones, when there are no errors.
    """
    thing = server.things["thing"]
    assert isinstance(thing, MyThing)
    # If we start the server/event loop, it gets recomputed and errors
    with caplog.at_level("ERROR"):
        with server.test_client() as tc:
            with tc.websocket_connect("/thing/ws") as ws:
                observe_properties(ws, ["selected", "double", "quadruple"])
                # Set the quantity - we should get updates for both properties
                thing.quantity = 4
                assert receive_property_updates(
                    ws, {"quadruple": 16, "double": 8, "selected": 4}
                )
                thing.quantity = 5
                assert receive_property_updates(
                    ws, {"quadruple": 20, "double": 10, "selected": 5}
                )
                thing.quantity2 = 1
                thing.selector = "q2"
                assert receive_property_updates(ws, {"selected": 1})
                thing.quantity2 = 3
                assert receive_property_updates(ws, {"selected": 3})
    assert len(caplog.records) == 0


def test_computedproperty_watch_for_changes_error_at_startup(server, caplog):
    """Test the behaviour if there's an error at startup in a getter."""
    thing = server.things["thing"]
    assert isinstance(thing, MyThing)

    # We select an unobservable property, so the watching coroutine will fail
    # with an error on startup.
    thing.selector = "unobservable"

    # If we start the server/event loop, it gets recomputed and errors
    with caplog.at_level("ERROR"):
        with server.test_client() as client:
            # We should log an error on start-up when the getter fails.
            # There seems to be some sort of concurrency issue with caplog.
            # If I don't have the short sleep below, I miss one of the records.
            if len(caplog.records) < 2:
                time.sleep(0.001)
            assert len(caplog.records) == 2
            assert check_getter_log_record(
                "selected", caplog.records[0], "thing.unobservable"
            )
            assert check_getter_log_record(
                "double_selected", caplog.records[1], "thing.selected"
            )

            # Trying to observe the broken property should fail.
            with client.websocket_connect("/thing/ws") as ws:
                # It can't be observed after the error happened.
                assert check_we_cannot_observe(ws, "selected", caplog)
                assert len(caplog.records) == 3
                # Neither can `double_selected`.
                assert check_we_cannot_observe(ws, "double_selected", caplog)
                assert len(caplog.records) == 4
                # We can still observe another property.
                observe_properties(ws, ["double"])
                # Check that we get a message, showing the event loop is OK.
                thing.quantity = 17
                assert receive_property_updates(ws, {"double": 34})


def test_computedproperty_watch_for_changes_error_after_startup(server, caplog):
    """Test the behaviour if there's an error after startup in a getter."""
    thing = server.things["thing"]
    assert isinstance(thing, MyThing)
    assert thing.selector == "q1"
    assert thing.properties["selected"].is_observable is True

    # The initial recomputation is fine, so everything starts up OK
    with caplog.at_level("ERROR", "labthings_fastapi.things.thing"):
        with server.test_client() as client:
            # No errors yet
            assert len(caplog.records) == 0

            # We should be OK to observe the property
            with client.websocket_connect("/thing/ws") as ws:
                observe_properties(ws, ["selected", "double", "double_selected"])
                # Set the quantity - we should get updates for both properties
                thing.quantity = 4
                assert receive_property_updates(
                    ws, {"double": 8, "selected": 4, "double_selected": 8}
                )
                # Select an unobservable property - this causes an error
                thing.selector = "unobservable"
                # We receive two errors on the websocket
                for name in ["selected", "double_selected"]:
                    msg = ws.receive_json()
                    assert msg["status"] == 500
                    assert f"'thing.{name}' is no longer observable" in msg["detail"]

                # We should log an error when the getter fails.
                assert len(caplog.records) == 2
                assert check_getter_log_record(
                    "selected", caplog.records[0], "thing.unobservable"
                )
                assert check_getter_log_record(
                    "double_selected", caplog.records[1], "thing.selected"
                )

                # other computed properties should not be broken
                thing.quantity = 7
                assert receive_property_updates(ws, {"double": 14})
    assert len(caplog.records) == 2  # Check there are no more errors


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


def test_recursion_in_server(caplog):
    """Computed properties that form an infinite loop should crash the server.

    This isn't a problem that's unique to computed properties, so I don't think
    there is any need to specifically guard against it: it would be an error
    if it was just a plain `builtins.property` (see above test).
    """
    server = lt.ThingServer.from_things({"thing": RecursionBomb})

    # If we start the server/event loop, the computed properties go wrong
    with caplog.at_level("ERROR"):
        with server.test_client() as client:
            # We should log an error on start-up when the getter fails.
            assert len(caplog.records) == 2
            # The first property fails because of a recursion error.
            # There's no designed-in guarantee that "a" will be first, but
            # it almost certainly will be.
            assert check_getter_log_record(
                "a", caplog.records[0], RecursionError("recursion depth exceeded")
            )
            # The second property can't recurse, because the first one is no longer
            # observable, so we get a different error.
            assert check_getter_log_record(
                "b", caplog.records[1], PropertyNotObservableError("thing.a")
            )

            # Trying to observe the broken property should fail.
            with client.websocket_connect("/thing/ws") as ws:
                # It can't be observed after the error happened.
                assert check_we_cannot_observe(ws, "a", caplog)
                assert len(caplog.records) == 3
                assert check_we_cannot_observe(ws, "b", caplog)
                assert len(caplog.records) == 4


async def test_start_watching_computed_properties(mocker):
    """Check the function to watch all computed properties on a Thing works.

    This checks that the relevant coroutine was started for each computed
    property.
    """
    thing = create_thing_without_server(MyThing)
    tg = mocker.AsyncMock()
    await start_watching_computed_properties(thing, tg)
    # There are 4 computed properties in MyThing
    assert tg.start.call_count == 4
    # Check for the awaits separately as order doesn't matter
    for name in ["double", "quadruple", "selected", "double_selected"]:
        watch_fn = thing.properties[name].get_descriptor()._watch_for_changes
        tg.start.assert_has_awaits([mocker.call(watch_fn, thing)])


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
            observe_properties(
                ws, ["quantity", "double", "quadruple", "selected", "double_selected"]
            )
            while True:
                print(ws.receive_json())
    else:
        raise ValueError(f"Action must be serve or observe, got '{args}'")
