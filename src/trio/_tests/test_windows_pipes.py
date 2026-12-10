from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

import trio

from .. import _core
from ..testing import check_one_way_stream, wait_all_tasks_blocked

# Mark all the tests in this file as being windows-only
pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="windows only")

assert (  # Skip type checking when not on Windows
    sys.platform == "win32" or not TYPE_CHECKING
)

if sys.platform == "win32":
    import _overlapped
    import msvcrt

    import cffi

    from .._core._windows_cffi import CData, ErrorCodes, _handle, kernel32
    from .._windows_pipes import PipeReceiveStream, PipeSendStream, create_pipe

    # Ask the kernel whether a handle really was opened with FILE_FLAG_OVERLAPPED.
    # Behaviour cannot tell us: whenever data is already available, both kinds of
    # handle complete synchronously, so `pending` / GetLastError look identical.
    _nt_ffi = cffi.FFI()
    _nt_ffi.cdef(
        """
        typedef int NTSTATUS;
        typedef unsigned long ULONG;
        typedef void *PVOID;
        typedef uintptr_t ULONG_PTR;
        typedef void *HANDLE;
        typedef struct {
            union { NTSTATUS Status; PVOID Pointer; } u;
            ULONG_PTR Information;
        } IO_STATUS_BLOCK, *PIO_STATUS_BLOCK;
        typedef struct { ULONG Mode; } FILE_MODE_INFORMATION,
                *PFILE_MODE_INFORMATION;
        NTSTATUS NtQueryInformationFile(HANDLE, PIO_STATUS_BLOCK, PVOID, ULONG, ULONG);
        """,
    )
    _ntdll = _nt_ffi.dlopen("ntdll.dll")
    _FILE_MODE_INFORMATION = 16
    _FILE_SYNCHRONOUS_IO = 0x10 | 0x20

    def _is_overlapped(handle: int | CData) -> bool:
        """True if *handle* was opened for overlapped I/O."""
        iosb = _nt_ffi.new("IO_STATUS_BLOCK *")
        info = _nt_ffi.new("FILE_MODE_INFORMATION *")
        # cffi resolves both the function and the struct field from the cdef
        # above, so mypy cannot see either one.
        status = _ntdll.NtQueryInformationFile(  # type: ignore[attr-defined]
            _nt_ffi.cast("HANDLE", handle),
            iosb,
            info,
            _nt_ffi.sizeof("FILE_MODE_INFORMATION"),
            _FILE_MODE_INFORMATION,
        )
        assert status == 0, f"NtQueryInformationFile failed: {status:#x}"
        return not (info.Mode & _FILE_SYNCHRONOUS_IO)  # type: ignore[attr-defined]


async def make_pipe() -> tuple[PipeSendStream, PipeReceiveStream]:
    """Makes a new pair of pipes."""
    r, w = create_pipe(overlapped=(True, True))
    return PipeSendStream(w), PipeReceiveStream(r)


def test_pipe_typecheck() -> None:
    with pytest.raises(TypeError):
        PipeSendStream(1.0)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        PipeReceiveStream(None)  # type: ignore[arg-type]


def test_pipe_overlapped_state_machine() -> None:
    """Body of CPython's test_windows_utils.PipeTests.test_pipe_overlapped.

    This is the part the handle flags actually control: a read with no data
    available must really go pending (ERROR_IO_PENDING), have no result yet
    (ERROR_IO_INCOMPLETE), and then complete once the writer runs. Passing it
    means the handles are wired up the way overlapped I/O expects, which is
    what readinto_overlapped / write_overlapped rely on.

    Ported from ``Lib/test/test_asyncio/test_windows_utils.py`` at 3.14.7
    (commit 823f0323ee6ec1402088b73bce1a38473cac36dc), with the constants
    taken from trio's own bindings instead of ``_winapi``.
    """
    read_handle, write_handle = create_pipe(overlapped=(True, True))
    try:
        reader = _overlapped.Overlapped()
        assert not reader.pending
        assert reader.error == 0

        # Nothing has been written yet, so this must actually go pending.
        reader.ReadFile(read_handle, 100)
        assert reader.pending
        assert reader.error == ErrorCodes.ERROR_IO_PENDING

        # A pending operation has no result to hand back. The bracketed prefix
        # is CPython's own formatting and is not localized, unlike strerror.
        with pytest.raises(OSError, match=r"\[WinError 996\]") as excinfo:
            reader.getresult()
        assert excinfo.value.winerror == 996  # ERROR_IO_INCOMPLETE

        writer = _overlapped.Overlapped()
        assert not writer.pending
        assert writer.error == 0
        writer.WriteFile(write_handle, b"hello")
        assert writer.error in (0, ErrorCodes.ERROR_IO_PENDING)

        # Same 100 ms as CPython's version of this test.
        assert (
            kernel32.WaitForSingleObject(_handle(writer.event), 100)
            == ErrorCodes.WAIT_OBJECT_0
        )

        assert not reader.pending
        assert reader.error == 996
        assert not writer.pending
        assert reader.getresult() == b"hello"
    finally:
        kernel32.CloseHandle(_handle(read_handle))
        kernel32.CloseHandle(_handle(write_handle))


async def test_pipe_error_on_close() -> None:
    # Make sure we correctly handle a failure from kernel32.CloseHandle
    r, w = create_pipe(overlapped=(True, True))

    send_stream = PipeSendStream(w)
    receive_stream = PipeReceiveStream(r)

    assert kernel32.CloseHandle(_handle(r))
    assert kernel32.CloseHandle(_handle(w))

    with pytest.raises(OSError, match=r"^\[WinError 6\] The handle is invalid$"):
        await send_stream.aclose()
    with pytest.raises(OSError, match=r"^\[WinError 6\] The handle is invalid$"):
        await receive_stream.aclose()


async def test_pipes_combined() -> None:
    write, read = await make_pipe()
    count = 2**20
    replicas = 3

    async def sender() -> None:
        async with write:
            big = bytearray(count)
            for _ in range(replicas):
                await write.send_all(big)

    async def reader() -> None:
        async with read:
            await wait_all_tasks_blocked()
            total_received = 0
            while True:
                # 5000 is chosen because it doesn't evenly divide 2**20
                received = len(await read.receive_some(5000))
                if not received:
                    break
                total_received += received

            assert total_received == count * replicas

    async with _core.open_nursery() as n:
        n.start_soon(sender)
        n.start_soon(reader)


async def test_async_with() -> None:
    w, r = await make_pipe()
    async with w, r:
        pass

    with pytest.raises(_core.ClosedResourceError):
        await w.send_all(b"")
    with pytest.raises(_core.ClosedResourceError):
        await r.receive_some(10)


async def test_close_during_write() -> None:
    w, _r = await make_pipe()
    async with _core.open_nursery() as nursery:

        async def write_forever() -> None:
            with pytest.raises(_core.ClosedResourceError) as excinfo:
                while True:
                    await w.send_all(b"x" * 4096)
            assert "another task" in str(excinfo.value)

        nursery.start_soon(write_forever)
        await wait_all_tasks_blocked(0.1)
        await w.aclose()


async def test_pipe_fully() -> None:
    # passing make_clogged_pipe tests wait_send_all_might_not_block, and we
    # can't implement that on Windows
    await check_one_way_stream(make_pipe, None)


def test_create_pipe_returns_int_handles() -> None:
    # _HandleHolder and msvcrt.open_osfhandle both require plain ints.
    h1, h2 = create_pipe(overlapped=(False, False))
    try:
        assert isinstance(h1, int)
        assert isinstance(h2, int)
    finally:
        kernel32.CloseHandle(_handle(h1))
        kernel32.CloseHandle(_handle(h2))


@pytest.mark.parametrize(
    "overlapped",
    [(True, True), (True, False), (False, True), (False, False)],
)
def test_create_pipe_overlapped_flags(
    overlapped: tuple[bool, bool],
) -> None:
    h1, h2 = create_pipe(overlapped=overlapped)
    try:
        assert (_is_overlapped(h1), _is_overlapped(h2)) == overlapped
    finally:
        kernel32.CloseHandle(_handle(h1))
        kernel32.CloseHandle(_handle(h2))


async def test_create_pipe_send_end() -> None:
    # The stdin wiring: the non-overlapped end becomes a plain fd for the child,
    # the overlapped end is the one trio writes to.
    read_handle, write_handle = create_pipe(overlapped=(False, True))
    read_fd = msvcrt.open_osfhandle(read_handle, os.O_RDONLY)
    stream = PipeSendStream(write_handle)
    try:
        await stream.send_all(b"hello")
        await stream.aclose()
        assert os.read(read_fd, 64) == b"hello"
    finally:
        os.close(read_fd)


async def test_create_pipe_receive_end() -> None:
    # The stdout/stderr wiring: the non-overlapped end is the child's, the
    # overlapped end is the one trio reads from.
    read_handle, write_handle = create_pipe(overlapped=(True, False))
    write_fd = msvcrt.open_osfhandle(write_handle, 0)
    stream = PipeReceiveStream(read_handle)
    try:
        os.write(write_fd, b"hello")
        assert await stream.receive_some(64) == b"hello"
    finally:
        os.close(write_fd)
        await stream.aclose()


async def test_create_pipe_eof_when_writer_closes() -> None:
    read_handle, write_handle = create_pipe(overlapped=(True, False))
    write_fd = msvcrt.open_osfhandle(write_handle, 0)
    stream = PipeReceiveStream(read_handle)
    try:
        os.close(write_fd)
        write_fd = -1
        # Closing the writer is EOF, not an error.
        assert await stream.receive_some(64) == b""
    finally:
        if write_fd >= 0:
            os.close(write_fd)
        await stream.aclose()


def test_import_trio_does_not_import_asyncio() -> None:
    # Regression test for #3551: trio used to reach into asyncio.windows_utils
    # for its subprocess pipes, which dragged all of asyncio (and with it
    # logging, concurrent.futures, ssl, ...) into every `import trio` on Windows.
    #
    # This has to run in a subprocess: importing trio here would be a no-op, and
    # pytest has usually imported asyncio itself by now.
    code = (
        "import sys, trio\n"
        "leftovers = sorted(\n"
        "    name for name in sys.modules"
        " if name == 'asyncio' or name.startswith('asyncio.')\n"
        ")\n"
        "assert not leftovers, leftovers\n"
    )
    env = dict(os.environ)
    # Make the child import *this* checkout, not some other installed copy.
    trio_root = str(Path(trio.__file__).parent.parent)
    env["PYTHONPATH"] = os.pathsep.join([trio_root, env.get("PYTHONPATH", "")])
    subprocess.run([sys.executable, "-c", code], check=True, env=env)
