"""Subclass `uvicorn.Server` so we can hook into the shutdown event."""

import socket
from collections.abc import Awaitable, Callable
from logging import getLogger

import anyio
from uvicorn import Server

logger = getLogger(__name__)


class ServerWithShutdownHandler(Server):
    """A subclass of `uvicorn.Server` that provides a shutdown hook."""

    shutdown_callback: Callable[[], Awaitable[None]] | None = None
    """This async function will be called before `uvicorn.Server.shutdown`."""

    shutdown_callback_timeout: float = 5
    """We will time out the shutdown callback function after this interval."""

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        """Call the callback function before this method is called on the superclass.

        :param sockets: a list of sockets that are open.
        :raises TimeoutError: if the shutdown callback takes too long.
        :raises RuntimeError: if the shutdown callback fails.
        """
        try:
            if self.shutdown_callback is not None:
                logger.info("Awaiting shutdown callback.")
                with anyio.fail_after(self.shutdown_callback_timeout):
                    await self.shutdown_callback()
        except TimeoutError as e:
            msg = "Shutdown callback timed out."
            logger.error(msg, exc_info=True)
            raise TimeoutError(msg) from e
        except Exception as e:
            msg = "Shutdown callback failed with an error."
            logger.error(msg, exc_info=True)
            raise RuntimeError(msg) from e
        finally:
            # Make sure we shut down, even if there's an error.
            await super().shutdown(sockets=sockets)
