"""Lifecycle tests that run a real Uvicorn server in a subprocess.

Unlike the unit tests in `test_server_catch_uvicorn_shutdown.py`, these start
a genuine server process, send it Ctrl+C (SIGINT), and check what happens.
"""

import re
import signal
import sys
from pathlib import Path
from subprocess import DEVNULL, PIPE  # noqa: S404  We only run our own script.

import anyio
import pytest
from anyio.abc import ByteReceiveStream

SHUTDOWN_SCRIPT = Path(__file__).with_name("test_server_catch_uvicorn_shutdown.py")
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

    The script run here is the ``__main__`` block of
    `test_server_catch_uvicorn_shutdown.py`: a real server whose shutdown
    callback raises an error. We start it, wait for it to be up, send Ctrl+C,
    and check the error is logged, Uvicorn finishes shutting down, and the
    process exits with an error code.
    """
    process = await anyio.open_process(
        [sys.executable, str(SHUTDOWN_SCRIPT)],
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
