"""Test the subclass that hooks in to `uvicorn.Server.shutdown`.

Most of these tests use mocks. ``test_ctrl_c_with_failing_shutdown_callback``
is the exception: it runs a real server in a subprocess, using the
``__main__`` block at the bottom of this file, and sends it Ctrl+C.
"""

import re
import signal
import sys
from subprocess import DEVNULL, PIPE  # noqa: S404  We only run our own script.
from unittest.mock import call

import anyio
import pytest
from anyio.abc import ByteReceiveStream
from fastapi import FastAPI
from uvicorn import Config

from labthings_fastapi.server._catch_uvicorn_shutdown import ServerWithShutdownHandler


async def test_serverwithshutdownhandler_shutdown_nocallback(mocker):
    """Check that shutdown is not broken if there's no callback."""
    superclass_shutdown = mocker.AsyncMock()
    mocker.patch("uvicorn.Server.shutdown", superclass_shutdown)
    app = FastAPI()
    server = ServerWithShutdownHandler(Config(app))

    # By default there's no handler present
    assert server.shutdown_callback is None
    # We should see no error, and Server.shutdown() should be called.
    await server.shutdown([])
    superclass_shutdown.assert_awaited_once_with(sockets=[])


async def test_serverwithshutdownhandler_shutdown_withcallback(mocker, caplog):
    """Check that we call the callback before the superclass function."""
    mocks = mocker.AsyncMock()
    mocker.patch("uvicorn.Server.shutdown", mocks.superclass_shutdown)
    app = FastAPI()
    server = ServerWithShutdownHandler(Config(app))

    # If a handler is present, it should be called as well.
    server.shutdown_callback = mocks.callback
    with caplog.at_level("INFO"):
        await server.shutdown([])
    # Check the calls are in the correct order (callback first)
    mocks.assert_has_calls([call.callback(), call.superclass_shutdown(sockets=[])])
    mocks.callback.assert_awaited_once()
    mocks.superclass_shutdown.assert_awaited_once_with(sockets=[])
    assert caplog.record_tuples == [
        (
            "labthings_fastapi.server._catch_uvicorn_shutdown",
            20,
            "Awaiting shutdown callback.",
        )
    ]


async def fail():
    """Raise an exception to test error handling."""
    raise RuntimeError("Callback failed.")


async def take_too_long():
    """Await a long sleep so we time out."""
    await anyio.sleep(10)


async def fail_baseexception():
    """Raise a BaseException that's not handled nicely."""
    raise BaseException("Base exception raised.")


@pytest.mark.parametrize(
    ("callback", "err", "match"),
    [
        (fail, RuntimeError, "Shutdown callback failed with an error."),
        (take_too_long, TimeoutError, "Shutdown callback timed out."),
        (fail_baseexception, BaseException, None),
    ],
)
async def test_serverwithshutdownhandler_shutdown_withcallback_err(
    mocker, caplog, callback, err, match
):
    """Check that an exception in the callback still runs the superclass function."""
    mocks = mocker.AsyncMock()
    mocker.patch("uvicorn.Server.shutdown", mocks.superclass_shutdown)
    app = FastAPI()
    server = ServerWithShutdownHandler(Config(app))
    # We get both shutdown functions from the same mock, so we can check they
    # are called in the right order. Our callback function is added as a side
    # effect of the mock, so that we can check the order of the calls.
    server.shutdown_callback = mocks.callback
    server.shutdown_callback_timeout = 0.001
    mocks.callback.side_effect = callback
    with caplog.at_level("ERROR"):
        with pytest.raises(err, match=match):
            await server.shutdown([])
    # Check the calls are in the correct order (callback first)
    # This makes sure the server shutdown routine ran as intended.
    mocks.assert_has_calls([call.callback(), call.superclass_shutdown(sockets=[])])
    mocks.callback.assert_awaited_once()
    mocks.superclass_shutdown.assert_awaited_once_with(sockets=[])
    if match is not None:
        # a BaseException will not be caught and logged, though it will
        # still call `shutdown` on the superclass.
        # Anything else should show up in the logs.
        # We ought to have an error-level record in the log
        # The code below checks that the intended error message is logged,
        # and that a traceback is included.
        assert len(caplog.records) == 1
        assert match in caplog.messages
        assert err.__name__ in caplog.text  # the traceback is in caplog.text
        assert callback.__name__ in caplog.text


STARTUP_PATTERN = re.compile(r"Uvicorn running on http://127\.0\.0\.1:(\d+) ")


async def read_until(stream: ByteReceiveStream, pattern: re.Pattern) -> str:
    """Accumulate output from a stream until it matches a pattern.

    Output arrives in arbitrary chunks, so we search the accumulated text
    rather than each chunk.

    :param stream: the stream to read from, e.g. a subprocess's stderr.
    :param pattern: the pattern to wait for.
    :return: everything read so far, including the match.
    :raises anyio.EndOfStream: if the stream closes before a match.
    """
    output = ""
    while not pattern.search(output):
        output += (await stream.receive()).decode()
    return output


async def read_to_end(stream: ByteReceiveStream) -> str:
    """Read a stream until it closes.

    :param stream: the stream to read from.
    :return: everything the stream produced.
    """
    output = ""
    try:
        while True:
            output += (await stream.receive()).decode()
    except anyio.EndOfStream:
        return output


@pytest.mark.lifecycle
@pytest.mark.skipif(
    sys.platform == "win32", reason="SIGINT can't be sent to a subprocess on Windows."
)
async def test_ctrl_c_with_failing_shutdown_callback():
    """Check a real server logs a failing shutdown callback, then still stops.

    The script run here is this file: its ``__main__`` block starts a real
    server whose shutdown callback raises an error. We start it, wait for it
    to be up, send Ctrl+C, and check the error is logged, Uvicorn finishes
    shutting down, and the process exits with an error code.
    """
    process = await anyio.open_process(
        [sys.executable, __file__],
        stdout=DEVNULL,
        stderr=PIPE,
    )
    assert process.stderr is not None
    try:
        with anyio.fail_after(10):
            startup_output = await read_until(process.stderr, STARTUP_PATTERN)
        process.send_signal(signal.SIGINT)  # This is what Ctrl+C sends.
        with anyio.fail_after(10):
            shutdown_output = await read_to_end(process.stderr)
            await process.wait()
    finally:
        # Make sure we never leave a server running, even if a check failed.
        if process.returncode is None:
            process.kill()
        await process.aclose()

    output = startup_output + shutdown_output
    # The failure is logged, with the traceback of the original error...
    assert "Shutdown callback failed with an error." in output
    assert "Oh Dear :(" in output
    # ...and Uvicorn still completes its own shutdown, after the callback.
    assert "Application shutdown complete" in output
    assert output.index("Shutdown callback failed") < output.index(
        "Application shutdown complete"
    )
    # The error propagates, so the process exits unsuccessfully.
    assert process.returncode == 1


if __name__ == "__main__":
    # This block lets us test a real server with a broken callback.
    # It's a pain to do this in unit tests, and I think
    # `test_serverwithshutdownhandler_shutdown_withcallback_err` is
    # the right thing to run. However, it was important to check it
    # in situ, so `test_ctrl_c_with_failing_shutdown_callback` (above)
    # runs this block in a subprocess and sends it Ctrl+C.

    async def bad_shutdown():
        raise RuntimeError("Oh Dear :(")

    try:
        app = FastAPI()
        server = ServerWithShutdownHandler(Config(app, port=0))
        server.shutdown_callback = bad_shutdown
        server.run()
    except KeyboardInterrupt:
        pass
