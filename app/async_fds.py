"""Ownership at the asyncio/libuv descriptor handoff."""

import asyncio
import os

try:
    import uvloop
except ImportError:
    uvloop = None


def uses_libuv() -> bool:
    return uvloop is not None and isinstance(asyncio.get_running_loop(), uvloop.Loop)


async def open_owned_pipes(fd_in: int, fd_out: int, limit: int):
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=limit)
    # libuv closes the integer before uvloop closes its attached FileIO.
    # Only the standard asyncio transports need the wrapper to own the fd.
    closefd = not uses_libuv()
    try:
        read_file = os.fdopen(fd_out, "rb", 0, closefd=closefd)
        read_transport, _ = await loop.connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(reader), read_file
        )
    except BaseException:
        os.close(fd_in)  # The writer has not been handed off yet.
        raise
    try:
        write_transport, protocol = await loop.connect_write_pipe(
            asyncio.streams.FlowControlMixin, os.fdopen(fd_in, "wb", 0, closefd=closefd)
        )
    except BaseException:
        read_transport.close()
        raise
    return reader, asyncio.StreamWriter(write_transport, protocol, reader, loop), read_transport
