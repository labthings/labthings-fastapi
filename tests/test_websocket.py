import anyio
import pytest

import labthings_fastapi as lt
from labthings_fastapi.exceptions import (
    InvocationCancelledError,
    PropertyNotObservableError,
)
from labthings_fastapi.message_broker import Message
from labthings_fastapi.problem_details import ProblemDetails
from labthings_fastapi.testing import create_thing_without_server
from labthings_fastapi.websockets import (
    assert_property_is_observable,
    relay_notifications_to_websocket,
)


class ThingWithProperties(lt.Thing):
    """A Thing with various different properties and actions.

    This is used by the earlier tests, ensuring properties may
    be observed.
    """

    dataprop: int = lt.property(default=0)
    non_property: int = 0

    def undecorated(self) -> int:
        """An undecorated function that returns an int."""
        return 0

    def python_property(self) -> int:
        """A property that isn't a LabThings property."""
        return 0

    @lt.property
    def funcprop(self) -> int:
        return 0

    @funcprop.setter
    def _set_funcprop(self, val: int) -> None:
        pass

    @lt.action
    def increment_dataprop(self):
        """Increment the data property."""
        self.dataprop += 1

    @lt.action
    def raise_error(self):
        r"""Raise an exception to test for error status."""
        self.dataprop += 1
        raise Exception("A deliberate failure.")

    @lt.action
    def cancel_myself(self):
        """Increment the data property, then pretend to be cancelled."""
        self.dataprop += 1
        raise InvocationCancelledError()


@pytest.fixture
def server():
    """Create a server, and add a MyThing test Thing to it."""
    server = lt.ThingServer.from_things({"thing": ThingWithProperties})
    return server


@pytest.fixture
def client(server):
    """Yield a TestClient connected to the server."""
    with server.test_client() as client:
        yield client


@pytest.fixture
def ws(client):
    """Yield a websocket connection to a server hosting a MyThing.

    This ensures the websocket is properly closed after the test, and
    avoids lots of indent levels.
    """
    with client.websocket_connect("/thing/ws") as ws:
        try:
            yield ws
        finally:
            ws.close(1000)


@pytest.fixture
def thing():
    """Create a ThingWithProperties, not connected to a server."""
    return create_thing_without_server(ThingWithProperties)


@pytest.mark.parametrize(
    ("msg_type", "msg_payload", "ws_msg", "log_msg"),
    [
        (
            "action",
            "completed",
            {
                "messageType": "actionStatus",
                "data": {"action name": "affordance", "status": "completed"},
            },
            None,
        ),
        (
            "property",
            100,
            {
                "messageType": "propertyStatus",
                "data": {"affordance": 100},
            },
            None,
        ),
        (
            "error",
            Exception("An error occurred"),
            ProblemDetails.from_exception(Exception("An error occurred")).model_dump(
                mode="json"
            ),
            None,
        ),
        (
            "error",
            None,
            None,
            "Got an error message with a bad payload:",
        ),
        (
            "stream",
            None,
            None,
            "bad type.",
        ),
    ],
)
async def test_relay_messages_to_websocket(
    mocker, caplog, msg_type, msg_payload, ws_msg, log_msg
):
    """Test that internal Message instances are correctly passed to the websocket."""
    send, recv = anyio.create_memory_object_stream[Message]()
    ws = mocker.AsyncMock()

    caplog.set_level("ERROR")
    async with anyio.create_task_group() as tg:
        tg.start_soon(relay_notifications_to_websocket, ws, recv)

        print("sending")
        await send.send(Message("thing", "affordance", msg_type, msg_payload))
        print("sent")
        await send.aclose()

    if ws_msg is None:
        assert ws.send_json.call_count == 0
    else:
        ws.send_json.assert_awaited_once_with(ws_msg)

    if log_msg is None:
        assert len(caplog.records) == 0
    else:
        assert len(caplog.records) == 1
        assert log_msg in caplog.records[0].getMessage()


@pytest.mark.parametrize(
    argnames=["name", "exception"],
    argvalues=[
        ("funcprop", PropertyNotObservableError),
        ("non_property", KeyError),
        ("python_property", KeyError),
        ("undecorated", KeyError),
        ("increment_dataprop", KeyError),
        ("missing", KeyError),
    ],
)
def test_observing_errors(thing, name, exception):
    """Check errors are raised if we observe an unsuitable property."""
    with pytest.raises(exception):
        assert assert_property_is_observable(thing, name)


def test_observing_dataprop_with_ws(client, ws):
    """Observe a data property with a websocket.

    This tests the property's value gets notified when it is
    set via PUT requests or via an action.
    """
    # Observe the property.
    ws.send_json(
        {
            "messageType": "addPropertyObservation",
            "data": {"dataprop": True},
        }
    )
    for val in [1, 10, 0]:
        # Set the property's value.
        client.put("/thing/dataprop", json=val)
        # Receive the message and check it's as expected.
        message = ws.receive_json(mode="text")
        assert message["messageType"] == "propertyStatus"
        assert message["data"]["dataprop"] == val
    # Increment the value with an action
    client.post("/thing/increment_dataprop")
    message = ws.receive_json(mode="text")
    assert message["messageType"] == "propertyStatus"
    assert message["data"]["dataprop"] == 1


@pytest.mark.parametrize(
    argnames=["name", "title", "status"],
    argvalues=[
        ("funcprop", "Not Observable", "403"),
        ("non_property", "Not Found", "404"),
        ("python_property", "Not Found", "404"),
        ("undecorated", "Not Found", "404"),
        ("increment_dataprop", "Not Found", "404"),
        ("missing", "Not Found", "404"),
    ],
)
def test_observing_dataprop_error_with_ws(ws, name, title, status):
    """Try to observe a functional/missing property with a websocket.

    This should fail: functional properties are not observable.
    """
    # Observe the property.
    ws.send_json(
        {
            "messageType": "addPropertyObservation",
            "data": {name: True},
        }
    )
    # Receive the message and check for the error.
    message = ws.receive_json(mode="text")
    assert message["error"]["title"] == title
    assert message["error"]["status"] == status


@pytest.mark.parametrize(
    argnames=["name", "final_status"],
    argvalues=[
        ("increment_dataprop", "completed"),
        ("raise_error", "error"),
        ("cancel_myself", "cancelled"),
    ],
)
def test_observing_action_with_ws(client, ws, name, final_status):
    """Observe an action with a websocket, checking the status changes correctly."""
    # Observe the property.
    ws.send_json(
        {
            "messageType": "addActionObservation",
            "data": {name: True},
        }
    )
    # Invoke the action (via HTTP)
    client.post(f"/thing/{name}")
    # We should see the status go through the expected sequence
    for expected_status in ["pending", "running", final_status]:
        message = ws.receive_json(mode="text")
        assert message["messageType"] == "actionStatus"
        assert message["data"]["status"] == expected_status


@pytest.mark.parametrize(
    "name", ["non_property", "python_property", "undecorated", "dataprop"]
)
def test_observing_action_error_with_ws(ws, name):
    """Try to observe something that's not an action, as an action.

    This should fail: observeAction should only work on actions.
    """
    # Observe the property.
    ws.send_json(
        {
            "messageType": "addActionObservation",
            "data": {name: True},
        }
    )
    # Receive the message and check for the error.
    message = ws.receive_json(mode="text")
    assert message["error"]["title"] == "Not Found"
    assert message["error"]["status"] == "404"
