from __future__ import annotations

import signal
import sys
from typing import TYPE_CHECKING, Protocol, NoReturn

import pytest

from trio._tests.pytest_plugin import SKIP_OPTIONAL_IMPORTS

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

if sys.platform == "win32" and sys.version_info < (3, 13):
    pytest.skip("PyPI pyrepl only supports unix", allow_module_level=True)

try:
    import trio._repl
except SystemExit:
    assert SKIP_OPTIONAL_IMPORTS
    pytest.skip(
        "we exit out of the REPL quickly if no pyrepl is found",
        allow_module_level=True,
    )


class ReplInput(Protocol):
    def __call__(self, prompt: str = "") -> str: ...


def build_repl_input(cmds: list[str]) -> Callable[[object, str], Awaitable[str]]:
    """
    Pass in a list of strings.
    Returns a callable that returns each string, each time its called
    When there are not more strings to return, raise EOFError
    """
    cmds_iter = iter(cmds)

    async def _repl_input_helper(_reader: object, _prompt: str) -> str:
        try:
            return next(cmds_iter)
        except StopIteration:
            raise EOFError from None

    return _repl_input_helper


async def test_build_repl_input() -> None:
    """Quick test of our helper function."""
    repl_input = build_repl_input(["cmd1"])
    assert await repl_input(None, "x") == "cmd1"
    with pytest.raises(EOFError):
        await repl_input(None, "x")


async def test_basic_interaction(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Run some basic commands through the interpreter while capturing stdout.
    Ensure that the interpreted prints the expected results.
    """
    console = trio._repl.TrioInteractiveConsole()
    repl_input = build_repl_input(
        [
            # evaluate simple expression and recall the value
            "x = 1",
            "print(f'{x=}')",
            # Literal gets printed
            "'hello'",
            # define and call sync function
            "def func():",
            "  print(x + 1)",
            "",
            "func()",
            # define and call async function
            "async def afunc():",
            "  return 4",
            "",
            "await afunc()",
            # import works
            "import sys",
            "sys.stdout.write('hello stdout\\n')",
        ],
    )
    monkeypatch.setattr(trio._repl, "repl_input", repl_input)
    await trio._repl.run_repl(console, None)
    out, _err = capsys.readouterr()
    assert out.splitlines() == ["x=1", "'hello'", "2", "4", "hello stdout", "13"]


async def test_system_exits_quit_interpreter(monkeypatch: pytest.MonkeyPatch) -> None:
    console = trio._repl.TrioInteractiveConsole()
    repl_input = build_repl_input(
        [
            "raise SystemExit",
        ],
    )
    monkeypatch.setattr(trio._repl, "repl_input", repl_input)
    with pytest.raises(SystemExit):
        await trio._repl.run_repl(console, None)


async def test_KI_interrupts(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    console = trio._repl.TrioInteractiveConsole()
    repl_input = build_repl_input(
        [
            "import signal, trio, trio.lowlevel",
            "async def f():",
            "  trio.lowlevel.spawn_system_task("
            "    trio.to_thread.run_sync,"
            "    signal.raise_signal, signal.SIGINT,"
            "  )",  # just awaiting this kills the test runner?!
            "  await trio.sleep_forever()",
            "  print('should not see this')",
            "",
            "await f()",
            "print('AFTER KeyboardInterrupt')",
        ],
    )
    monkeypatch.setattr(trio._repl, "repl_input", repl_input)
    await trio._repl.run_repl(console, None)
    out, err = capsys.readouterr()
    assert "KeyboardInterrupt" in err
    assert "should" not in out
    assert "AFTER KeyboardInterrupt" in out


async def test_system_exits_in_exc_group(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    console = trio._repl.TrioInteractiveConsole()
    repl_input = build_repl_input(
        [
            "import sys",
            "if sys.version_info < (3, 11):",
            "  from exceptiongroup import BaseExceptionGroup",
            "",
            "raise BaseExceptionGroup('', [RuntimeError(), SystemExit()])",
            "print('AFTER BaseExceptionGroup')",
        ],
    )
    monkeypatch.setattr(trio._repl, "repl_input", repl_input)
    await trio._repl.run_repl(console, None)
    out, _err = capsys.readouterr()
    # assert that raise SystemExit in an exception group
    # doesn't quit
    assert "AFTER BaseExceptionGroup" in out


async def test_system_exits_in_nested_exc_group(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    console = trio._repl.TrioInteractiveConsole()
    repl_input = build_repl_input(
        [
            "import sys",
            "if sys.version_info < (3, 11):",
            "  from exceptiongroup import BaseExceptionGroup",
            "",
            "raise BaseExceptionGroup(",
            "  '', [BaseExceptionGroup('', [RuntimeError(), SystemExit()])])",
            "print('AFTER BaseExceptionGroup')",
        ],
    )
    monkeypatch.setattr(trio._repl, "repl_input", repl_input)
    await trio._repl.run_repl(console, None)
    out, _err = capsys.readouterr()
    # assert that raise SystemExit in an exception group
    # doesn't quit
    assert "AFTER BaseExceptionGroup" in out


async def test_base_exception_captured(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    console = trio._repl.TrioInteractiveConsole()
    repl_input = build_repl_input(
        [
            # The statement after raise should still get executed
            "raise BaseException",
            "print('AFTER BaseException')",
        ],
    )
    monkeypatch.setattr(trio._repl, "repl_input", repl_input)
    await trio._repl.run_repl(console, None)
    out, err = capsys.readouterr()
    assert "_threads.py" not in err
    assert "_repl.py" not in err
    assert "AFTER BaseException" in out


async def test_exc_group_captured(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    console = trio._repl.TrioInteractiveConsole()
    repl_input = build_repl_input(
        [
            # The statement after raise should still get executed
            "raise ExceptionGroup('', [KeyError()])",
            "print('AFTER ExceptionGroup')",
        ],
    )
    monkeypatch.setattr(trio._repl, "repl_input", repl_input)
    await trio._repl.run_repl(console, None)
    out, _err = capsys.readouterr()
    assert "AFTER ExceptionGroup" in out


async def test_base_exception_capture_from_coroutine(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    console = trio._repl.TrioInteractiveConsole()
    repl_input = build_repl_input(
        [
            "async def async_func_raises_base_exception():",
            "  raise BaseException",
            "",
            # This will raise, but the statement after should still
            # be executed
            "await async_func_raises_base_exception()",
            "print('AFTER BaseException')",
        ],
    )
    monkeypatch.setattr(trio._repl, "repl_input", repl_input)
    await trio._repl.run_repl(console, None)
    out, err = capsys.readouterr()
    assert "_threads.py" not in err
    assert "_repl.py" not in err
    assert "AFTER BaseException" in out


async def test_ki_capture(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    console = trio._repl.TrioInteractiveConsole()
    first = True
    looped = False

    async def repl_input(reader: object, prompt: object) -> NoReturn:
        nonlocal first, looped
        if first:
            first = False
            signal.raise_signal(signal.SIGINT)  # this person hit ctrl+c
        else:
            looped = True
            raise EOFError from None
        raise NotImplementedError

    monkeypatch.setattr(trio._repl, "repl_input", repl_input)
    await trio._repl.run_repl(console, None)

    _out, err = capsys.readouterr()
    assert "KeyboardInterrupt" in err
    assert looped


EXAMPLE_LOCALS = locals()


def test_trio_repl_runs_repl(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # ideally we could just run `python -m trio`, but it's annoying to set up
    # the environment for that. so, we can just use a mock :/
    class FakeReader:
        pass

    monkeypatch.setattr(trio._repl.readline, "_get_reader", lambda: FakeReader())

    repl_input = build_repl_input(
        [
            "trio.sleep",
        ],
    )
    monkeypatch.setattr(trio._repl, "repl_input", repl_input)

    trio._repl.main(EXAMPLE_LOCALS)
    out, err = capsys.readouterr()
    assert "import trio" in err
    assert "function sleep" in out
