from __future__ import annotations

import itertools
import os
import sys
from typing import TYPE_CHECKING

from . import _core
from ._abc import ReceiveStream, SendStream
from ._core._windows_cffi import (
    INVALID_HANDLE_VALUE,
    CData,
    ErrorCodes,
    FileFlags,
    _handle,
    ffi,
    get_winerror,
    kernel32,
    raise_winerror,
)
from ._util import ConflictDetector, final

assert sys.platform == "win32" or not TYPE_CHECKING

# XX TODO: don't just make this up based on nothing.
DEFAULT_RECEIVE_SIZE = 65536

# Same shape as asyncio.windows_utils, so the retry behaviour stays comparable.
_PIPE_COUNTER = itertools.count()
_MAX_PIPE_ATTEMPTS = 20
_PIPE_BUFSIZE = 8192
_NMPWAIT_WAIT_FOREVER = 0xFFFFFFFF


def create_pipe(*, overlapped: tuple[bool, bool]) -> tuple[int, int]:
    """Create a connected one-way pipe pair, using only cffi bindings.

    ``overlapped`` says whether the read end and the write end respectively
    should be opened in overlapped mode. Returns ``(read_handle, write_handle)``
    as plain integers, i.e. already in the form ``msvcrt.open_osfhandle`` and
    ``_HandleHolder`` want them. Data written to the second handle comes out of
    the first.

    Behaviour mirrors CPython's ``Lib/asyncio/windows_utils.py::pipe()``
    (3.14.7, commit 823f0323ee6ec1402088b73bce1a38473cac36dc), rewritten on
    top of trio's own cffi bindings instead of ``_winapi``.
    """
    open_mode = FileFlags.PIPE_ACCESS_INBOUND | FileFlags.FILE_FLAG_FIRST_PIPE_INSTANCE
    if overlapped[0]:
        open_mode |= FileFlags.FILE_FLAG_OVERLAPPED
    write_flags = FileFlags.FILE_FLAG_OVERLAPPED if overlapped[1] else FileFlags(0)

    name = ""
    h1: CData | None = None
    h2: CData | None = None
    try:
        for attempt in range(_MAX_PIPE_ATTEMPTS + 1):
            # pid + counter + 64 random bits: unique, and unguessable so nobody
            # can squat the name ahead of us. FILE_FLAG_FIRST_PIPE_INSTANCE then
            # turns a collision into a hard failure instead of a silent connect
            # to a stranger's pipe instance.
            name = (
                rf"\\.\pipe\trio-pipe-{os.getpid()}-{next(_PIPE_COUNTER)}-"
                f"{os.urandom(8).hex()}"
            )
            h1 = kernel32.CreateNamedPipeW(
                name,
                open_mode,
                0,  # PIPE_WAIT, byte type, byte read mode
                1,  # nMaxInstances
                0,  # nOutBufferSize -- the write end lives in the client
                _PIPE_BUFSIZE,  # nInBufferSize
                _NMPWAIT_WAIT_FOREVER,  # nDefaultTimeOut
                ffi.NULL,  # default security attributes, so not inheritable
            )
            if h1 != INVALID_HANDLE_VALUE:
                break
            h1 = None
            error = get_winerror()
            if attempt == _MAX_PIPE_ATTEMPTS or error not in (
                ErrorCodes.ERROR_PIPE_BUSY,
                ErrorCodes.ERROR_ACCESS_DENIED,
            ):
                # Pass the code we already read: last-error is per-thread and
                # anything may have overwritten it since (a GC finalizer, an
                # audit hook, another library). Re-reading here would raise a
                # different code than the one we just decided on.
                raise_winerror(error)

        assert h1 is not None  # the loop above either breaks with a handle or raises

        h2 = kernel32.CreateFileW(
            name,
            FileFlags.GENERIC_WRITE,
            FileFlags(0),  # dwShareMode
            ffi.NULL,
            FileFlags.OPEN_EXISTING,
            write_flags,
            ffi.NULL,
        )
        if h2 == INVALID_HANDLE_VALUE:
            h2 = None
            raise_winerror()

        # The client handle above has already connected, so this either reports
        # ERROR_PIPE_CONNECTED or would block on a pipe with no client yet.
        # Never make it wait: create_pipe() is called synchronously.
        connected = kernel32.ConnectNamedPipe(_handle(h1), ffi.NULL)
        if not connected:
            error = get_winerror()
            if error != ErrorCodes.ERROR_PIPE_CONNECTED:
                raise_winerror(error)

        return int(ffi.cast("intptr_t", h1)), int(ffi.cast("intptr_t", h2))
    except BaseException:
        if h1 is not None:
            kernel32.CloseHandle(_handle(h1))
        if h2 is not None:
            kernel32.CloseHandle(_handle(h2))
        raise


# See the comments on _unix_pipes._FdHolder for discussion of why we set the
# handle to -1 when it's closed.
class _HandleHolder:
    def __init__(self, handle: int) -> None:
        self.handle = -1
        if not isinstance(handle, int):
            raise TypeError("handle must be an int")
        self.handle = handle
        _core.register_with_iocp(self.handle)

    @property
    def closed(self) -> bool:
        return self.handle == -1

    def close(self) -> None:
        if self.closed:
            return
        handle = self.handle
        self.handle = -1
        if not kernel32.CloseHandle(_handle(handle)):
            raise_winerror()

    def __del__(self) -> None:
        self.close()


@final
class PipeSendStream(SendStream):
    """Represents a send stream over a Windows named pipe that has been
    opened in OVERLAPPED mode.
    """

    def __init__(self, handle: int) -> None:
        self._handle_holder = _HandleHolder(handle)
        self._conflict_detector = ConflictDetector(
            "another task is currently using this pipe",
        )

    async def send_all(self, data: bytes | bytearray | memoryview[int]) -> None:
        with self._conflict_detector:
            if self._handle_holder.closed:
                raise _core.ClosedResourceError("this pipe is already closed")

            if not data:
                await _core.checkpoint()
                return

            try:
                written = await _core.write_overlapped(self._handle_holder.handle, data)
            except BrokenPipeError as ex:
                raise _core.BrokenResourceError from ex
            # By my reading of MSDN, this assert is guaranteed to pass so long
            # as the pipe isn't in nonblocking mode, but... let's just
            # double-check.
            assert written == len(data)

    async def wait_send_all_might_not_block(self) -> None:
        with self._conflict_detector:
            if self._handle_holder.closed:
                raise _core.ClosedResourceError("This pipe is already closed")

            # not implemented yet, and probably not needed
            await _core.checkpoint()

    def close(self) -> None:
        self._handle_holder.close()

    async def aclose(self) -> None:
        self.close()
        await _core.checkpoint()


@final
class PipeReceiveStream(ReceiveStream):
    """Represents a receive stream over an os.pipe object."""

    def __init__(self, handle: int) -> None:
        self._handle_holder = _HandleHolder(handle)
        self._conflict_detector = ConflictDetector(
            "another task is currently using this pipe",
        )

    async def receive_some(self, max_bytes: int | None = None) -> bytes | bytearray:
        with self._conflict_detector:
            if self._handle_holder.closed:
                raise _core.ClosedResourceError("this pipe is already closed")

            if max_bytes is None:
                max_bytes = DEFAULT_RECEIVE_SIZE
            else:
                if not isinstance(max_bytes, int):
                    raise TypeError("max_bytes must be integer >= 1")
                if max_bytes < 1:
                    raise ValueError("max_bytes must be integer >= 1")

            buffer = bytearray(max_bytes)
            try:
                size = await _core.readinto_overlapped(
                    self._handle_holder.handle,
                    buffer,
                )
            except BrokenPipeError:
                if self._handle_holder.closed:
                    raise _core.ClosedResourceError(
                        "another task closed this pipe",
                    ) from None

                # Windows raises BrokenPipeError on one end of a pipe
                # whenever the other end closes, regardless of direction.
                # Convert this to the Unix behavior of returning EOF to the
                # reader when the writer closes.
                #
                # And since we're not raising an exception, we have to
                # checkpoint. But readinto_overlapped did raise an exception,
                # so it might not have checkpointed for us. So we have to
                # checkpoint manually.
                await _core.checkpoint()
                return b""
            else:
                del buffer[size:]
                return buffer

    def close(self) -> None:
        self._handle_holder.close()

    async def aclose(self) -> None:
        self.close()
        await _core.checkpoint()
