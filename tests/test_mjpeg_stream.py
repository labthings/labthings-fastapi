import io
import logging
import os
import re
import sys
import threading
import time
from subprocess import PIPE  # noqa: S404  All subprocess commands are static strings
from unittest import mock

import anyio
import httpx2
import pytest
from anyio import from_thread, to_thread
from PIL import Image

import labthings_fastapi as lt
from labthings_fastapi.message_broker import Message, MessageBroker
from labthings_fastapi.outputs.mjpeg_stream import (
    Frame,
    MJPEGStream,
    check_jpeg_bytes,
)


def make_jpeg(colour: str) -> bytes:
    """Return a 10x10 JPEG of the given colour."""
    image = Image.new("RGB", (10, 10), colour)
    dest = io.BytesIO()
    image.save(dest, "jpeg")
    return dest.getvalue()


class Telly(lt.Thing):
    _stream_thread: threading.Thread
    _streaming: bool = False
    framerate: float = 1000
    frame_limit: int = 9999
    frame_event: threading.Event | None = None
    initial_delay: float = 0

    stream = lt.outputs.MJPEGStreamDescriptor()

    def __init__(self, break_shutdown: bool = False, **kwargs):
        super().__init__(**kwargs)
        if break_shutdown:
            MessageBroker.close_streams = mock.AsyncMock()

    def __enter__(self):
        self._streaming = True
        self._stream_thread = threading.Thread(target=self._make_images)
        self._stream_thread.start()

    def __exit__(self, exc_t, exc_v, exc_tb):
        self._streaming = False
        if self.frame_event:
            # Trigger an iteration of the loop, so that it
            # will terminate rather than hang forever
            self.frame_event.set()
        self._stream_thread.join()

    def _make_images(self):
        """Stream a series of solid colours"""
        colours = ["#F00", "#0F0", "#00F"]
        jpegs = [make_jpeg(c) for c in colours]

        if self.initial_delay > 0:
            time.sleep(self.initial_delay)

        i = 0
        while self._streaming and (i < self.frame_limit or self.frame_limit < 0):
            if self.frame_event:
                self.frame_event.wait()
                self.frame_event.clear()
            else:
                time.sleep(1 / self.framerate)
            self.stream.add_frame(jpegs[i % len(jpegs)])
            i = i + 1
        self.stream.stop()
        self._streaming = False


@pytest.fixture
def server():
    """Yield a ThingServer with the `Telly` thing."""
    return lt.ThingServer.from_things({"telly": Telly})


@pytest.fixture
def telly(server):
    """Yield a Telly thing from the server."""
    telly = server.things["telly"]
    assert isinstance(telly, Telly)
    return telly


def test_check_jpeg_bytes(jpeg_bytes):
    """Check the check_jpeg_bytes function works correctly"""
    assert check_jpeg_bytes(jpeg_bytes) is True
    assert check_jpeg_bytes(b"00000000") is False


def test_frame_repr(jpeg_bytes):
    """Make sure Frame objects don't print JPEG data."""
    frame = Frame(jpeg_bytes, 437895043, 1)
    # I'll be explicit here: I want to make sure there's no dump
    # of the bytes.
    assert 'b"' not in repr(frame)
    # I can also just test the known repr:
    assert repr(frame) == (
        f"Frame(index=1, timestamp=437895043, content=<{len(jpeg_bytes)} bytes>)"
    )
    assert str(frame) == repr(frame)


def test_frame_fields(jpeg_bytes):
    """Check the data fields of Frame.

    This checks all three data fields, and also checks that the
    `frame` property mirrors `content` and raises a `DeprecationWarning`.
    """
    frame = Frame(jpeg_bytes, 673788563746545, 1)
    assert frame.content == jpeg_bytes
    assert frame.timestamp == 673788563746545
    assert frame.index == 1
    with pytest.warns(DeprecationWarning, match="'content'"):
        assert frame.frame == jpeg_bytes


def test_grab_and_shutdown(server: lt.ThingServer, telly: Telly):
    """Check we can grab frames, and shut down cleanly.

    This test uses an Event to synchronise new frames with the various
    methods we're calling to retrieve them. This is intended to make the
    test suite faster and less reliant on `time.sleep`.

    We check that `grab_frame` and `next_frame_size` both work when the
    camera emits frames.

    We verify that the stream can be stopped, though we don't shut down any
    long-running listeners, because limitations in TestClient mean this
    isn't possible. It would be possible if we spun up an actual HTTP server,
    but that's quite high-effort.

    The async grab functions need to run in the event loop, which happens in
    a background thread during the `with server.test_client()` block. We use
    the thing server interface to run tasks in the event loop for convenience.
    """
    telly.frame_event = threading.Event()  # Make timings more deterministic.
    with server.test_client():
        # this `with` block starts an event loop and runs the server.

        # Grab some frames and check we get a JPEG back
        for _ in range(3):
            assert telly._stream_thread.is_alive()  # Catch premature termination
            # Start the coroutine to grab a frame
            future = telly._thing_server_interface.start_async_task_soon(
                telly.stream.grab_frame
            )
            # then use the event to trigger the next frame.
            telly.frame_event.set()
            # then wait for the coroutine to finish
            frame = future.result()
            # this should return a valid JPEG, which we can (sort of) check below
            assert check_jpeg_bytes(frame)

        # Repeat the process for grabbing a frame to test `next_frame_size`
        future = telly._thing_server_interface.start_async_task_soon(
            telly.stream.next_frame_size
        )
        telly.frame_event.set()
        size = future.result()  # wait for the frame to be grabbed
        assert isinstance(size, int)
        assert size > 0

        # Close all streams
        telly.stream.stop()

    # The background thread gets shut down by `Telly.__exit__`.


@pytest.fixture
def broker() -> MessageBroker:
    """A MessageBroker object."""
    return MessageBroker()


@pytest.fixture
def mjpeg_stream(mocker, broker):
    """An MJPEGStream object with a mocked Thing."""
    thing = mocker.Mock()
    tsi = thing._thing_server_interface
    tsi.message_broker = broker
    tsi.start_async_task_soon.side_effect = from_thread.run

    def publish(message: Message) -> None:
        from_thread.run(broker.publish, message)

    tsi.publish.side_effect = publish
    thing.name = "thing"
    yield MJPEGStream(thing, "stream")


@pytest.fixture
def jpeg_bytes():
    "Make a small, valid, pink JPEG image."
    return make_jpeg("#F0F")


async def test_grab_frame(mjpeg_stream, jpeg_bytes):
    """Test we can add a frame in a thread and grab its bytes."""
    # Listen for the next frame (grab_frame) then add a frame.
    async with anyio.create_task_group() as tg:
        handle = tg.start_soon(mjpeg_stream.grab_frame)
        await to_thread.run_sync(mjpeg_stream.add_frame, jpeg_bytes)
    assert handle.return_value is jpeg_bytes


async def test_grab_frame_with_metadata(mjpeg_stream, jpeg_bytes):
    """Test we can add a frame in a thread and grab it."""
    # Listen for the next frame (grab_frame_with_metadata) then add a frame.
    timestamp = time.monotonic_ns()
    async with anyio.create_task_group() as tg:
        handle = tg.start_soon(mjpeg_stream.grab_frame_with_metadata)
        await to_thread.run_sync(mjpeg_stream.add_frame, jpeg_bytes, timestamp)
    assert handle.return_value.content is jpeg_bytes
    assert handle.return_value.index == 0
    assert handle.return_value.timestamp == timestamp


async def test_next_frame_size(mjpeg_stream, jpeg_bytes):
    """Test we can add a frame in a thread and grab its size."""
    # Listen for the next frame (next_frame_size) then add a frame.
    async with anyio.create_task_group() as tg:
        handle = tg.start_soon(mjpeg_stream.next_frame_size)
        await to_thread.run_sync(mjpeg_stream.add_frame, jpeg_bytes)
    assert handle.return_value == len(jpeg_bytes)


async def grab_three_frames_with_generator(stream: MJPEGStream) -> list[Frame]:
    """Grab three frames and return them in a list."""
    frames = []
    async for frame in stream.frames():
        frames.append(frame)
        if len(frames) >= 3:
            break
    return frames


async def test_frames(mjpeg_stream, jpeg_bytes, broker):
    """Check we can get a few frames from the generator.

    This test also makes sure we don't end up with dangling
    streams that are no longer wanted.
    """
    async with anyio.create_task_group() as tg:
        handle = tg.start_soon(grab_three_frames_with_generator, mjpeg_stream)
        await to_thread.run_sync(mjpeg_stream.add_frame, jpeg_bytes)
        await to_thread.run_sync(mjpeg_stream.add_frame, jpeg_bytes)
        await to_thread.run_sync(mjpeg_stream.add_frame, jpeg_bytes)
    frames = handle.return_value
    assert len(frames) == 3
    for i, f in enumerate(frames):
        assert isinstance(f, Frame)
        assert f.content is jpeg_bytes
        assert f.index == i
    # Emit another frame, to ensure it deletes the stream
    await to_thread.run_sync(mjpeg_stream.add_frame, jpeg_bytes)
    # Check there's no streams left connected
    assert len(broker._subscriptions["thing"]["stream"]) == 0


async def test_frames_with_junk(mjpeg_stream, jpeg_bytes, broker):
    """Check we can get a few frames from the generator.

    This test also makes sure we don't end up with dangling
    streams that are no longer wanted.

    In this test, we also send some messages that aren't frames - they
    should be silently ignored.

    Note that we need checkpoints after `broker.publish()` to permit a
    context switch, otherwise the buffer will overflow.
    """
    junk_message = Message("thing", "stream", "stream", None)
    async with anyio.create_task_group() as tg:
        handle = tg.start_soon(grab_three_frames_with_generator, mjpeg_stream)
        await broker.publish(junk_message)
        await anyio.lowlevel.checkpoint()
        await to_thread.run_sync(mjpeg_stream.add_frame, jpeg_bytes)
        await broker.publish(junk_message)
        await anyio.lowlevel.checkpoint()
        await broker.publish(junk_message)
        await anyio.lowlevel.checkpoint()
        await broker.publish(junk_message)
        await anyio.lowlevel.checkpoint()
        await to_thread.run_sync(mjpeg_stream.add_frame, jpeg_bytes)
        await to_thread.run_sync(mjpeg_stream.add_frame, jpeg_bytes)
    frames = handle.return_value
    assert len(frames) == 3
    for i, f in enumerate(frames):
        assert isinstance(f, Frame)
        assert f.content is jpeg_bytes
        assert f.index == i
    # Emit another frame, to ensure it deletes the stream
    await to_thread.run_sync(mjpeg_stream.add_frame, jpeg_bytes)
    # Check there's no streams left connected
    assert len(broker._subscriptions["thing"]["stream"]) == 0


async def grab_three_frames_from_old_generator(stream: MJPEGStream) -> list[bytes]:
    """Grab three frames from the old-style generator"""
    frames = []
    with pytest.warns(DeprecationWarning, match="'frames'"):
        async for frame in stream.frame_async_generator():
            frames.append(frame)
            if len(frames) >= 3:
                break
    return frames


async def test_frame_async_generator(mjpeg_stream, jpeg_bytes, broker):
    """Check we can get a few frames from the old generator.

    This test also makes sure we don't end up with dangling
    streams that are no longer wanted.
    """
    async with anyio.create_task_group() as tg:
        handle = tg.start_soon(grab_three_frames_from_old_generator, mjpeg_stream)
        await to_thread.run_sync(mjpeg_stream.add_frame, jpeg_bytes)
        await to_thread.run_sync(mjpeg_stream.add_frame, jpeg_bytes)
        await to_thread.run_sync(mjpeg_stream.add_frame, jpeg_bytes)
    frames = handle.return_value
    assert len(frames) == 3
    for f in frames:
        assert isinstance(f, bytes)
        assert f is jpeg_bytes
    # Emit another frame, to ensure it deletes the stream
    await to_thread.run_sync(mjpeg_stream.add_frame, jpeg_bytes)
    # Check there's no streams left connected
    assert len(broker._subscriptions["thing"]["stream"]) == 0


async def test_dropped_frames(mjpeg_stream, jpeg_bytes, broker, caplog):
    """Test what happens when a subscribed stream is full.

    Note that the MessageBroker functionality is also tested in
    test_message_broker.py::test_sending_to_full_stream.
    """
    send, recv = anyio.create_memory_object_stream[Message](1)
    await broker.subscribe("thing", "stream", send)
    caplog.set_level(logging.DEBUG)
    caplog.clear()
    # The first message sits in the buffer, the second gets dropped
    # (note that we create the streams with a buffer size of 1 above).
    await to_thread.run_sync(mjpeg_stream.add_frame, jpeg_bytes)
    await to_thread.run_sync(mjpeg_stream.add_frame, jpeg_bytes)
    print(caplog.records)
    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == logging.DEBUG
    msg = caplog.records[0].getMessage()
    assert msg.startswith("Could not pass notification to")
    assert msg.endswith("as it was full.")
    # We should summarise the length of the JPEG, not include
    # the JPEG bytes.
    assert f"<{len(jpeg_bytes)} bytes>" in msg
    # We want to make sure we're not dumping JPEGs to the log
    assert 'b"' not in msg


async def test_add_frame(mjpeg_stream, jpeg_bytes, broker):
    """Check that frames are validated when we add them to the stream."""
    send, recv = anyio.create_memory_object_stream[Message](1)
    await broker.subscribe("thing", "stream", send)

    # Add a valid frame - this should all work fine.
    timestamp = time.monotonic()
    await to_thread.run_sync(mjpeg_stream.add_frame, jpeg_bytes, timestamp)
    # Verify the frame resulted in a message
    message = await recv.receive()
    assert message.thing == "thing"
    assert message.affordance == "stream"
    assert message.message_type == "stream"
    assert message.payload.index == 0
    assert message.payload.content is jpeg_bytes
    assert message.payload.timestamp == timestamp

    # Add a valid frame without a timestamp.
    await to_thread.run_sync(mjpeg_stream.add_frame, jpeg_bytes)
    # Verify the frame resulted in a message
    message = await recv.receive()
    assert message.thing == "thing"
    assert message.affordance == "stream"
    assert message.message_type == "stream"
    assert message.payload.index == 1
    assert message.payload.content is jpeg_bytes
    # We don't know the exact time the second frame was added, but it
    # should be an integer, and shouldn't be before the first one.
    # On Windows, the resolution may be worse than 1ns, hence allowing
    # equality.
    assert isinstance(message.payload.timestamp, int)
    assert message.payload.timestamp >= timestamp

    # Add a frame that's not a valid JPEG - should raise an error.
    with pytest.raises(ValueError, match="Invalid JPEG"):
        await to_thread.run_sync(mjpeg_stream.add_frame, b"invalidbytes")


SEPARATOR = b"--frame\r\nContent-Type: image/jpeg"


def test_mjpeg_stream_http(server: lt.ThingServer, telly: Telly):
    """Verify the MJPEG stream works, and is shut down cleanly.

    Each time a new frame is sent, the stream actually emits three chunks
    of data: the frame separator, the frame itself, and a newline.

    The `Telly` will send exactly 3 JPEGs. A `threading.Event` is used
    to keep the `Telly` and the receiver in sync. Without this, we would
    either have to rely on slowing down the test with `time.sleep` or
    risk dropped frames.

    This test also verifies the stream is shut down by the server
    when it's stopped - if it wasn't terminated by the server, the
    `client.stream()` call would hang indefinitely.
    """
    telly.frame_limit = 3  # stream 3 frames and then stop
    telly.frame_event = threading.Event()
    with server.test_client() as client:
        with client.stream("GET", "/telly/stream") as response:
            telly.frame_event.set()  # Start the images streaming
            response.raise_for_status()
            chunks = []
            for b in response.iter_bytes():
                print(f"got {len(b)} bytes")
                # Each JPEG results in 3 parts - separator, frame, and newline.
                # the first one should be a separator (we'll error if it's not)
                if b.startswith(SEPARATOR):
                    chunks.append(b)
                else:
                    chunks[-1] += b
                if b == b"\r\n":
                    # We've got the end of a frame - send the next one
                    telly.frame_event.set()

    # Check the received data contained the expected number of frames
    assert len(chunks) == 3
    for chunk in chunks:
        assert chunk.startswith(SEPARATOR)
        # Check each chunk is a JPEG
        stripped = chunk[len(SEPARATOR) :].strip(b"\r\n")
        assert len(stripped) > 10, "empty frame received"
        assert check_jpeg_bytes(stripped)
    assert telly.stream.last_frame_i == 2


def test_viewer_page(server):
    """Test the little HTML viewer page that's included for convenience."""
    with server.test_client() as client:
        with client.stream("GET", "/telly/stream/viewer") as response:
            response.raise_for_status()
            response.read()
            assert "<img src='/telly/stream'>" in response.text


@pytest.mark.slow
@pytest.mark.parametrize("broken", [False, True])
async def test_clean_shutdown_with_connected_stream(broken):
    """Check that the server closes the connection when it's shut down."""
    # Because we're using a Thing defined in this module, we need to make it
    # importable (in the subprocess).
    # This is done by setting `PYTHONPATH` in the subprocess.
    tests_folder = os.path.dirname(__file__)
    path_with_tests_appended = os.pathsep.join(sys.path + [tests_folder])
    env = os.environ.copy() | {"PYTHONPATH": path_with_tests_appended}
    logging.info("Starting server in a subprocess...")
    process = await anyio.open_process(
        [
            "labthings-server",
            "--port",
            "0",
            "--json",
            lt.ThingServerConfig(
                things={
                    "telly": {
                        "cls": "tests.test_mjpeg_stream:Telly",
                        "kwargs": {"break_shutdown": broken},
                    }
                }
            ).model_dump_json(),
        ],
        env=env,
        stdout=PIPE,
        stderr=PIPE,
    )  # noqa: S607
    assert process.stderr is not None
    port: int | None = None
    # The loop below will check each line of output from the subprocess.
    # We'll check up to 10 lines, looking for the pattern that tells us it's
    # started successfully on a given port.
    # The choice of 10 lines, and a timeout of 2 seconds per line, is a bit
    # arbitrary - but it means this test will fail if it's not started after
    # a maximum of 20 seconds, which feels sensible to me.
    for _ in range(10):
        with anyio.fail_after(2):
            msg = await process.stderr.receive()
            pattern = r"Uvicorn running on http://127.0.0.1:(\d+) "
            match = re.search(pattern, msg.decode())
            if match:
                port = int(match.group(1))
                break
    logging.info(f"Started up successfully on port {port}")
    # Connect to the MJPEG stream
    client = httpx2.AsyncClient(base_url=f"http://127.0.0.1:{port}/")
    async with client.stream("GET", "/telly/stream") as response:
        response.raise_for_status()
        # Receive 3 frames to verify it's streaming images
        aiter = response.aiter_bytes()
        for _ in range(3):
            # Each JPEG results in 3 parts - separator, frame, and newline.
            # the first one should be a separator (we'll error if it's not)
            assert (await anext(aiter)).startswith(SEPARATOR)
            assert check_jpeg_bytes((await anext(aiter)))
            assert (await anext(aiter)) == b"\r\n"
        # Tell the server to stop while the stream is still open
        process.terminate()
        terminate_called = time.time()
        async for _data in aiter:
            # keep receiving until the stream stops or we time out
            if time.time() - terminate_called > 0.1:
                if broken:
                    # Without the graceful shutdown code, this loop will
                    # go on forever. Terminate it after it's run for 100ms
                    # to avoid a horribly long test.
                    break
                else:
                    # If the stream hasn't closed within 100ms, fail the test.
                    raise TimeoutError("Stream is still going :(")

    # Stop the server, and check it shuts down within 1s.
    with anyio.fail_after(1):
        await process.wait()


if __name__ == "__main__":
    """This block allows you to connect manually with a web browser.

    This is intended to allow manual testing with a web browser.
    The newer tests now do actually start a real server, so this isn't
    as crucial as it once was.
    """
    thing_server = lt.ThingServer.from_things({"telly": Telly})
    tv = thing_server.things["telly"]
    assert isinstance(tv, Telly)
    tv.framerate = 6
    tv.frame_limit = -1
    thing_server.serve()
