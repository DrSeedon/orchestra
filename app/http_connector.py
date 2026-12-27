"""Keep a cancelled TCP handoff from closing a reused descriptor."""

import asyncio

import aiohttp

from app.async_fds import uses_libuv


class UvloopConnector(aiohttp.TCPConnector):
    async def _wrap_create_connection(self, *args, addr_infos=None, req, timeout,
                                      client_error=aiohttp.ClientConnectorError, **kwargs):
        if addr_infos is None:  # Older aiohttp passes host and port directly.
            return await super()._wrap_create_connection(
                *args, req=req, timeout=timeout, client_error=client_error, **kwargs
            )

        import aiohappyeyeballs
        from aiohttp.helpers import ceil_timeout

        async with ceil_timeout(timeout.sock_connect, ceil_threshold=timeout.ceil_threshold):
            try:
                sock = await aiohappyeyeballs.start_connection(
                    addr_infos=addr_infos, local_addr_infos=self._local_addr_infos,
                    happy_eyeballs_delay=self._happy_eyeballs_delay, interleave=self._interleave,
                    loop=self._loop, socket_factory=self._socket_factory,
                )
            except OSError as exc:
                raise client_error(req.connection_key, exc) from exc
            if kwargs.get("ssl") and self._ssl_shutdown_timeout:
                kwargs["ssl_shutdown_timeout"] = self._ssl_shutdown_timeout
            try:
                return await self._wrap_existing_connection(
                    *args, sock=sock, req=req, timeout=timeout, client_error=client_error, **kwargs
                )
            except (asyncio.CancelledError, asyncio.TimeoutError):
                # uvloop 0.22 opens the fd before awaiting connection_made,
                # but attaches the socket only afterwards. On cancellation
                # libuv closes the fd while Python may still retain its number.
                sock.detach()
                raise


def client_session(**kwargs):
    if uses_libuv():
        kwargs["connector"] = UvloopConnector()
    return aiohttp.ClientSession(**kwargs)
