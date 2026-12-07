"""The ``labmux`` command line.

This is the first thing a newcomer touches, so it is built around three
promises:

* **It works in an empty directory.**  ``labmux init`` writes a simulated
  demo bench; ``labmux check``, ``labmux chat`` and ``labmux serve`` then run
  on it without hardware.
* **Every error says what to do next.**  Errors are printed as ``error:``
  and, on the next line, ``hint:`` (from :class:`~labmux.errors.LabmuxError`)
  with exit status 1; usage errors exit with 2; ``--debug`` adds the
  traceback.  An unexpected exception is reported as a bug, not as a
  wall of text.
* **One process owns a lab.**  ``chat``, ``serve``, ``mcp``, ``call``,
  ``read`` and ``check --connect`` start the lab and hold its lock; the core
  refuses a second process, and the refusal says how to reach the running
  one.  The owning process writes ``<state_dir>/console.json`` (mode 0600:
  url, operator token, pid, start time) while it hosts the operator console,
  and that file is how ``labmux console`` and ``labmux estop`` reach it.  So
  the operator token is stored in that one file, readable by this account
  only, and printed in one place: the sign-in link, on the operator's own
  terminal.

What happens when a program that owns a lab ends is the same everywhere:
closing a lab cancels its jobs and stops no device (an incubator must keep
its temperature).  If jobs are still active, the command lists them and
their devices; on a terminal it asks once whether to stop all devices now
(``Lab.emergency_stop``, which then stays engaged until an operator resets
it), and without one it prints the devices that may still be running to
stderr.  It never stops devices silently and never leaves silently.

Human output goes to stdout and diagnostics to stderr; ``--json`` prints
machine-readable output and nothing else on stdout.  ``labmux mcp`` is the
exception: its stdout carries the MCP protocol and nothing else.  Optional
dependencies (the web console, the MCP SDK, model providers) are imported
inside the commands that need them.

Every command is a coroutine and :func:`amain` runs one inside the caller's
event loop, so tests drive the commands that serve (``serve``, ``mcp
--console``) on a free port and stop them with an event; :func:`main` is the
console script around it (one ``asyncio.run`` per process, Ctrl-C and
SIGTERM handled in the loop).  Nothing global is installed at import time.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import json
import os
import secrets
import signal
import sys
import time
import traceback
import urllib.parse
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

from labmux import __version__
from labmux.errors import AuditError, ConfigurationError, LabmuxError

if TYPE_CHECKING:
    from labmux.agent import AgentLimits, ModelBackend
    from labmux.automations import AutomationStore
    from labmux.chat import StdinLines
    from labmux.config import LabConfig
    from labmux.context import CallContext
    from labmux.lab import Lab
    from labmux.safety.approval import ApprovalDecision, ApprovalRequest
    from labmux.tools import Toolset
    from labmux.web import ConsoleInfo

__all__ = ["amain", "build_parser", "main"]

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_INTERRUPTED = 130

#: Where a lab configuration is looked for when neither -c nor $LABMUX_CONFIG says.
DEFAULT_CONFIG = "lab.yaml"
CONSOLE_FILE = "console.json"
CLIENT_TOKEN_FILE = "mcp-client-token"
#: How long ``labmux estop`` waits for a running lab to answer (an emergency
#: stop can take up to about three times the lab's stop timeout).
_HTTP_TIMEOUT_S = 90.0
#: How long ``labmux call`` waits for a request it withdrew (Ctrl-C at the approval prompt) to end.
_WITHDRAW_TIMEOUT_S = 10.0
_LOOPBACK = ("127.0.0.1", "localhost", "::1", "[::1]")
_STOP_BY_HAND = "If something must stop now, use the instruments' own stop or power switches."
#: How much of an emergency stop's reason ``labmux estop engage`` sends.  The lab keeps 500
#: characters of it; a watchdog that passes a whole log excerpt must not make the request
#: larger than the console takes (64 KiB, also with every character escaped in JSON).
_MAX_REASON_CHARS = 2000


class UsageError(Exception):
    """A command line that cannot be carried out as written (exit status 2)."""


# -- input and output ------------------------------------------------------------------------------


def _is_tty(stream: object) -> bool:
    try:
        return bool(stream.isatty())  # type: ignore[attr-defined]
    except (AttributeError, ValueError, OSError):
        return False


def _terminal() -> bool:
    """Whether a person is at a terminal: stdin and stderr are both terminals."""
    return _is_tty(sys.stdin) and _is_tty(sys.stderr)


def _one_line(text: object, limit: int = 300) -> str:
    """Untrusted text (a device's answer, a name from a file) as one printable line."""
    from labmux.safety.approval import plain

    return plain(str(text), limit)


def _requester_text(text: object, limit: int = 120) -> str:
    """What a requester wrote (who engaged a stop, and why): hidden characters shown as escapes.

    The lab's own formatter (:func:`labmux.safety.approval.one_line`), so that
    such text reads the same here as in the terminal chat and the console page.
    """
    from labmux.safety.approval import one_line

    return one_line(text, limit)


@dataclasses.dataclass
class _Io:
    """The streams of one command, the event that ends a command that serves, and the keyboard."""

    out: TextIO
    err: TextIO
    stop: asyncio.Event
    #: The command waits on :attr:`stop` itself; a signal sets it instead of cancelling.
    watching: bool = False
    _lines: StdinLines | None = None

    def say(self, text: str = "") -> None:
        """Human output (stdout)."""
        self._write(self.out, text)

    def note(self, text: str = "") -> None:
        """Diagnostics, progress and prompts (stderr)."""
        self._write(self.err, text)

    @staticmethod
    def _write(stream: TextIO, text: str) -> None:
        encoding = getattr(stream, "encoding", None) or "utf-8"
        try:
            text.encode(encoding)
        except (UnicodeEncodeError, LookupError):
            text = text.encode("ascii", errors="replace").decode("ascii")
        with contextlib.suppress(OSError, ValueError):
            stream.write(text + "\n")
            stream.flush()

    def json(self, data: object) -> None:
        self.say(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False, default=str))

    async def read_line(self) -> str | None:
        """The next line typed on stdin (without its end), or ``None`` at the end of input."""
        if self._lines is None:
            from labmux.chat import StdinLines

            self._lines = StdinLines()
        try:
            line = await anext(self._lines)
        except StopAsyncIteration:
            return None
        return line.rstrip("\r\n")

    async def ask(self, prompt: str) -> str | None:
        with contextlib.suppress(OSError, ValueError):
            self.err.write(prompt)
            self.err.flush()
        return await self.read_line()

    async def close(self) -> None:
        if self._lines is not None:
            await self._lines.aclose()


def _printable(text: object) -> str:
    """Text for the terminal with its lines kept and every control character shown as a space.

    Error messages quote what devices answered and what files contain; an
    escape sequence in there must not reach the operator's terminal.
    """
    return "".join(ch if ch == "\n" or ch.isprintable() else " " for ch in str(text))


def _print_error(io: _Io, exc: LabmuxError, debug: bool) -> None:
    if debug:
        io.note(_printable("".join(traceback.format_exception(exc)).rstrip()))
    io.note(f"error: {_printable(exc.message)}")
    if exc.hint:
        io.note(f"hint: {_printable(exc.hint)}")


# -- the configuration -----------------------------------------------------------------------------


def _config_path(ns: argparse.Namespace) -> Path:
    """``-c``, else ``$LABMUX_CONFIG``, else ``./lab.yaml``; an error saying how to get one."""
    given = getattr(ns, "config", None)
    if given:
        path = Path(given).expanduser()
        if not path.is_file():
            raise ConfigurationError(
                f"there is no lab configuration at {path}",
                hint="Check the path, or create a configuration with 'labmux init'.",
            )
        return path
    env = os.environ.get("LABMUX_CONFIG")
    if env:
        path = Path(env).expanduser()
        if not path.is_file():
            raise ConfigurationError(
                f"LABMUX_CONFIG names {path}, which does not exist",
                hint="Correct or unset LABMUX_CONFIG, or pass -c PATH.",
            )
        return path
    path = Path(DEFAULT_CONFIG)
    if path.is_file():
        return path
    raise ConfigurationError(
        f"no lab configuration found: no -c option, no LABMUX_CONFIG, and no {DEFAULT_CONFIG} here",
        hint="Run 'labmux init' to write a simulated demo bench to ./lab.yaml, or pass -c PATH.",
    )


def _load(ns: argparse.Namespace) -> tuple[LabConfig, Path]:
    from labmux.config import load_config

    path = _config_path(ns)
    try:
        config, base = load_config(path)
    except UnicodeDecodeError as exc:
        raise ConfigurationError(
            f"{path} is not UTF-8 text ({exc.reason} at byte {exc.start})",
            hint="Save the file as UTF-8 (some editors on Windows write UTF-16 when asked for 'Unicode').",
        ) from exc
    except OSError as exc:
        raise ConfigurationError(
            f"cannot read {path}: {type(exc).__name__}: {exc}",
            hint="Check the path and that this account may read the file.",
        ) from exc
    assert base is not None  # loaded from a file
    return config, path


def _automation_store(path: Path) -> AutomationStore:
    """Where the saved automations of the lab configured in ``path`` live: ``automations/`` beside it."""
    from labmux.automations import AutomationStore

    return AutomationStore(path.resolve().parent / "automations")


def _state_dir(config: LabConfig, path: Path, simulate: bool) -> Path:
    """The lab's state directory, as ``build_lab`` works it out."""
    from labmux.config import state_paths

    state = state_paths(config, path.resolve().parent, simulate=simulate).state_dir
    assert state is not None  # a configuration file's lab always has one
    return state


def _audit_paths(config: LabConfig, path: Path, simulate: bool) -> tuple[Path, Path]:
    """The audit log and its anchor file, as ``build_lab`` works them out."""
    from labmux.config import state_paths

    paths = state_paths(config, path.resolve().parent, simulate=simulate)
    assert paths.audit_path is not None  # a configuration file's lab always has them
    assert paths.anchor_path is not None
    return paths.audit_path, paths.anchor_path


def _build(ns: argparse.Namespace, io: _Io, *, strict: bool = True) -> tuple[Lab, LabConfig, Path]:
    """Load and assemble the lab (nothing is connected), and show its warnings on stderr.

    ``strict=False`` for the commands that only look (``devices``,
    ``describe``): a device that cannot be built - a plugin that does not
    load - is listed as out of service instead of hiding the whole lab.  A
    command that starts the lab keeps the default: it does not start without
    a device it was told to have.
    """
    from labmux.config import build_lab

    config, path = _load(ns)
    lab = build_lab(
        config, simulate=bool(getattr(ns, "simulate", False)), base_dir=path.resolve().parent, strict=strict
    )
    for warning in lab.warnings:
        io.note(f"warning: {_one_line(warning, 2000)}")
    return lab, config, path


def _bare_lab(config: LabConfig, path: Path, simulate: bool) -> Lab:
    """The lab's state (latch, audit log, lock) without its devices: for ``estop`` when no process runs it."""
    from labmux.config import build_lab

    policy = config.safety.model_copy(update={"allow": [], "deny": [], "interlocks": [], "rules": []})
    bare = config.model_copy(update={"devices": {}, "plugins": [], "safety": policy, "transports": {}})
    return build_lab(bare, simulate=simulate, base_dir=path.resolve().parent)


def _operator(ns: argparse.Namespace) -> str:
    given = getattr(ns, "operator", None)
    if given:
        return str(given)
    import getpass

    try:
        return getpass.getuser() or "operator"
    except Exception:  # no user name in this environment (a container, a service)
        return "operator"


def _operator_ctx(operator: str, **changes: Any) -> CallContext:
    from labmux.context import CallContext

    return CallContext(actor=operator, source="terminal", operator=True, **changes)


# -- the running lab: console.json -----------------------------------------------------------------


def _lock_holder(state_dir: Path) -> bool:
    """Whether another labmux process (or another lab object in this one) operates the lab now.

    :raises ConfigurationError: the lock file is there but cannot be opened
        (another account's lab, a read-only directory): then nobody can tell,
        and saying "a process operates it" would send the reader the wrong way.
    """
    from labmux.safety.lock import ProcessLock

    path = state_dir / "lab.lock"
    if not path.exists():
        return False  # no lab was ever started here; asking must not create the directory
    lock = ProcessLock(path)
    try:
        lock.acquire()
    except ConfigurationError as exc:
        if "already being operated" in exc.message:
            return True
        raise
    lock.release()
    return False


def _running_console(state_dir: Path) -> dict[str, Any] | None:
    """What ``console.json`` says about the console of the process that operates the lab, if one does."""
    file = state_dir / CONSOLE_FILE
    if not file.is_file():
        return None
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("url"), str)
        or not isinstance(data.get("token"), str)
    ):
        return None
    if not _lock_holder(state_dir):
        # Left behind by a process that ended without cleaning up; nobody serves it.
        with contextlib.suppress(OSError):
            file.unlink()
        return None
    return data


def _private_dir(state_dir: Path) -> None:
    """Create the state directory for files that hold a token: it and missing parents ``0700``.

    Whoever can write the directory can replace ``console.json`` and send
    ``labmux estop`` and ``labmux console`` to another address.  A directory
    that exists already is left as it is (it is the lab's); one that others
    can write is reported by the lab itself when it starts, among its
    warnings, so it is not reported a second time here.
    """
    from labmux.safety.lock import private_dir

    private_dir(state_dir)


def _write_console_file(
    state_dir: Path | None, url: str, token: str, *, public_url: str | None = None
) -> Path | None:
    """Write ``console.json`` (0600) for ``labmux console`` and ``labmux estop``.

    ``url`` is where this computer reaches the console (``labmux estop`` uses
    it); ``public_url``, if set, is the address people open in a browser
    (``labmux console`` shows the sign-in link with it).
    """
    from labmux.safety.lock import private_file

    if state_dir is None:
        return None
    _private_dir(state_dir)
    file = state_dir / CONSOLE_FILE
    temporary = state_dir / f".{CONSOLE_FILE}.{os.getpid()}.tmp"
    data: dict[str, Any] = {"url": url, "token": token, "pid": os.getpid(), "started_at": time.time()}
    if public_url is not None:
        data["public_url"] = public_url
    fd = private_file(temporary)
    try:
        with contextlib.suppress(OSError):
            os.fchmod(fd, 0o600)  # also if a stale temporary file was there with another mode
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
    except BaseException:
        with contextlib.suppress(OSError):
            temporary.unlink()
        raise
    os.replace(temporary, file)
    return file


def _remove_console_file(file: Path | None) -> None:
    """Remove ``console.json`` if it is still this process's."""
    if file is None:
        return
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if isinstance(data, dict) and data.get("pid") == os.getpid():
        with contextlib.suppress(OSError):
            file.unlink()


def _sign_in_url(url: str, token: str) -> str:
    return f"{url.rstrip('/')}/#token={urllib.parse.quote(token, safe='')}"


def _public_url(ns: argparse.Namespace, config: LabConfig) -> str | None:
    """The console's public address: ``--public-url``, else ``server.public_url``; checked, as an origin."""
    value = getattr(ns, "public_url", None) or config.server.public_url
    if value is None:
        return None
    from labmux.web.security import parse_public_url

    origin, _host = parse_public_url(value)
    return origin


def _note_public_url(io: _Io, public_url: str | None) -> None:
    """The warning printed when the console answers under a public address (a forwarding proxy)."""
    if public_url is None:
        return
    io.note("")
    io.note(f"WARNING: the console also answers under the public address {public_url}.")
    io.note(
        "WARNING: whoever can open that address and has the sign-in link operates the lab - commands, "
        "approvals, the emergency stop. TLS is the business of the proxy in front (labmux has none), and "
        "no proxy header (X-Forwarded-*, Forwarded) is trusted."
    )
    io.note("")


def _owned_elsewhere(exc: ConfigurationError, state_dir: Path | None) -> ConfigurationError:
    """The core's refusal to open a lab that another process operates, with the way to that process."""
    if state_dir is None or "already being operated" not in exc.message:
        return exc
    console = _running_console(state_dir)
    if console is not None:
        hint = (
            f"That process hosts the operator console at {console['url']}/ - 'labmux console' opens it "
            "(and 'labmux estop' reaches it). MCP clients connect to its /mcp endpoint if it was "
            "started with 'labmux serve --mcp'."
        )
    else:
        hint = (
            "That process has no operator console. Use it where it runs (its chat, its MCP client), "
            "or stop it and start the lab with 'labmux serve', which hosts the console that other "
            "programs reach."
        )
    return ConfigurationError(exc.message, hint=hint, details=exc.details)


# -- starting and leaving a lab --------------------------------------------------------------------


async def _start(lab: Lab, io: _Io, *, report: bool = True) -> None:
    """Start the lab (taking its lock) and say what is out of service.

    ``report=False``: the caller prints each device's state itself (``check
    --connect``), so the devices that could not be connected are not listed here too.
    """
    known = len(lab.warnings)
    try:
        results = await lab.start()
    except ConfigurationError as exc:
        raise _owned_elsewhere(exc, lab.state_dir) from None
    # Devices the lab did not connect because the emergency stop is engaged: said once, below.
    latched = _held_back(lab)
    for device_id, error in results.items():
        if error and device_id not in latched and report:
            message = _one_line(error.get("message", "could not connect"), 500)
            hint = error.get("hint")
            io.note(
                f"out of service: {device_id}: {message}" + (f" ({_one_line(hint, 500)})" if hint else "")
            )
    # What starting found (a latch restored from the audit log ...); the rest was shown by _build.
    for warning in lab.warnings[known:]:
        io.note(f"warning: {_one_line(warning, 2000)}")
    if lab.estop.engaged:
        io.note(
            f"THE EMERGENCY STOP IS ENGAGED ({_one_line(lab.estop.reason)}): nothing that acts will run "
            "until an operator resets it ('labmux estop reset --note ...', or the console)."
        )
    if latched and report:
        io.note(
            f"not connected while the emergency stop is engaged: {', '.join(latched)} - nothing was "
            "initialised; resetting the emergency stop connects them ('labmux estop reset --note ...', "
            "or the console)."
        )


def _held_back(lab: Lab) -> list[str]:
    """The devices that are not connected because the emergency stop is engaged."""
    devices = lab.status().get("devices") or {}
    return [d for d, info in devices.items() if isinstance(info, Mapping) and info.get("connection")]


def _job_line(job: Any) -> str:
    what = f"{job.device_id}.{job.command}" if job.command else (job.title or job.kind)
    return f"  {job.id}  {_one_line(what, 120)}  {job.state.value}"


async def _leave(lab: Lab, io: _Io, *, operator: str, command: str, ask: bool) -> None:
    """The exit procedure of a program that owns a lab: never stop devices silently, never leave silently.

    Closing the lab (which the caller does next) cancels the unfinished jobs
    and stops no device.  If there are such jobs they and their devices are
    listed; with ``ask`` (a person at a terminal) the question "stop all
    devices now?" is asked once, and a yes engages the emergency stop.
    """
    active = list(lab.jobs.active())
    if not active:
        return
    devices = sorted(
        {d for job in active for d in (job.devices or ({job.device_id} if job.device_id else set()))}
    )
    io.note(f"{len(active)} job(s) are still active:")
    for job in active:
        io.note(_job_line(job))
    io.note(
        "Leaving cancels these jobs but does not stop any device: "
        + (", ".join(devices) if devices else "(no device)")
        + " may still be running."
    )
    if not ask:
        io.note(f"devices that may still be running: {', '.join(devices) or '(none)'}")
        return
    answer = await io.ask("Stop all devices now? [y/N] ")
    if (answer or "").strip().lower() not in ("y", "yes"):
        io.note(f"Not stopped. Devices that may still be running: {', '.join(devices) or '(none)'}")
        return
    summary = await lab.emergency_stop(
        f"stopped by {operator} when leaving 'labmux {command}'", ctx=_operator_ctx(operator)
    )
    _print_stop_summary(io, summary, to_err=True)
    io.note(
        "The emergency stop stays engaged until an operator resets it "
        "('labmux estop reset --note ...', or the console)."
    )


def _print_stop_summary(io: _Io, summary: Mapping[str, Any], *, to_err: bool = False) -> None:
    write = io.note if to_err else io.say
    devices = summary.get("devices")
    if isinstance(devices, Mapping):
        confirmed = sorted(
            d for d, r in devices.items() if isinstance(r, Mapping) and r.get("outcome") == "stopped"
        )
        others = {d: r for d, r in devices.items() if d not in confirmed}
        if confirmed:
            # Accepted, not "at rest": the summary's message (below) says what that means.
            write(f"accepted the stop: {', '.join(confirmed)}")
        for device_id, result in sorted(others.items()):
            outcome = result.get("outcome") if isinstance(result, Mapping) else result
            error = result.get("error") if isinstance(result, Mapping) else None
            write(
                f"NOT CONFIRMED: {device_id}: {_one_line(outcome)}"
                + (f" - {_one_line(error)}" if error else "")
            )
    still = summary.get("jobs_still_running")
    if isinstance(still, list) and still:
        # The terminal chat and the console page show this key in the same words.
        write(f"jobs still running: {_one_line(', '.join(map(str, still)), 1000)}")
    for key in ("warning", "message"):
        if summary.get(key):
            write(("WARNING: " if key == "warning" else "") + _one_line(summary[key], 2000))
    for problem in summary.get("problems") or ():
        write(f"problem: {_one_line(problem, 1000)}")


async def _until_stopped(io: _Io, awaitable: Awaitable[Any]) -> tuple[bool, Any]:
    """Run ``awaitable`` until it ends or :attr:`_Io.stop` is set.  ``(finished, result)``."""
    task = asyncio.ensure_future(awaitable)
    stopper = asyncio.ensure_future(io.stop.wait())
    try:
        await asyncio.wait({task, stopper}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stopper.cancel()
    if task.done():
        return True, task.result()
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    return False, None


# -- backends --------------------------------------------------------------------------------------


def _backend_factory(config: LabConfig, ns: argparse.Namespace) -> Callable[[], ModelBackend]:
    """Make the configured model backend once now (so that a mistake shows at once) and a factory for more.

    ``--backend`` / ``--model`` win over the configuration's ``agent`` section.
    The CLI never reads or prints credentials: a backend takes its own from
    the environment and says what to do when it has none.
    """
    from labmux.registry import registry

    name = getattr(ns, "backend", None) or config.agent.backend
    model = getattr(ns, "model", None) or config.agent.model
    cls = registry.get("backends", name)
    kwargs: dict[str, Any] = dict(config.agent.options)
    if model:
        kwargs["model"] = model

    def make() -> ModelBackend:
        try:
            backend: ModelBackend = cls(**kwargs)
        except TypeError as exc:
            raise ConfigurationError(
                f"the model backend {name!r} does not accept these settings: {exc}",
                hint="Check agent.options and agent.model in the lab configuration.",
            ) from exc
        return backend

    first: list[ModelBackend] = [make()]

    def factory() -> ModelBackend:
        return first.pop() if first else make()

    return factory


def _limits(config: LabConfig) -> AgentLimits:
    from labmux.agent import AgentLimits

    known = {f.name for f in dataclasses.fields(AgentLimits)}
    values: dict[str, int] = {}
    for key, value in config.agent.limits.items():
        if key not in known:
            raise ConfigurationError(
                f"agent.limits: there is no limit {key!r}",
                hint=f"The limits are: {', '.join(sorted(known))}.",
            )
        if isinstance(value, float) and not value.is_integer():
            raise ConfigurationError(f"agent.limits.{key} must be a whole number, not {value}")
        values[key] = int(value)
    return AgentLimits(**values)


def _agent_problems(config: LabConfig) -> list[str]:
    """What is wrong with the configuration's ``agent`` section, found without making a backend.

    ``labmux check`` reports these with everything else; ``chat`` and
    ``serve`` would otherwise be the first to find them.  The backend is not
    made (that may need credentials, or a package that only the chat needs):
    its settings are only matched against what its class accepts.
    """
    import inspect

    from labmux.registry import registry

    problems: list[str] = []
    try:
        _limits(config)
    except ConfigurationError as exc:
        problems.append(exc.message + (f" ({exc.hint})" if exc.hint else ""))
    name = config.agent.backend
    try:
        cls = registry.get("backends", name)
    except LabmuxError as exc:
        problems.append(f"agent.backend: {exc.message}" + (f" ({exc.hint})" if exc.hint else ""))
        return problems
    settings: dict[str, Any] = dict(config.agent.options)
    if config.agent.model:
        settings["model"] = config.agent.model
    try:
        inspect.signature(cls).bind(**settings)
    except TypeError as exc:
        problems.append(
            f"the model backend {name!r} does not accept these settings: {exc} "
            "(check agent.options and agent.model)"
        )
    except ValueError:  # no signature to compare with: the backend checks when it is made
        pass
    return problems


def _require(what: str, *needs: tuple[str, str]) -> None:
    """Refuse if a package of ``needs`` (``(module, extra)`` pairs) is missing, naming every missing one."""
    import importlib.util

    missing = [(module, extra) for module, extra in needs if importlib.util.find_spec(module) is None]
    if not missing:
        return
    modules = " and ".join(repr(module) for module, _ in missing)
    extras = ",".join(dict.fromkeys(extra for _, extra in missing))
    raise ConfigurationError(
        f"{what} needs the Python package{'s' if len(missing) > 1 else ''} {modules}, "
        f"which {'are' if len(missing) > 1 else 'is'} not installed",
        hint=f"Install {'them' if len(missing) > 1 else 'it'} with: pip install 'labmux[{extras}]'",
    )


# -- the operator console --------------------------------------------------------------------------


def _reachable_url(host: str, port: int, allowed_hosts: Sequence[str]) -> str:
    """The console's address as a person opens it: not a wildcard address such as 0.0.0.0.

    For a console that listens on every address, the first ``--allowed-host``
    is the name others use, else this computer's name.
    """
    import socket

    name = host.strip("[]")
    if name in ("", "0.0.0.0", "::", "0:0:0:0:0:0:0:0"):
        name = allowed_hosts[0] if allowed_hosts else socket.gethostname()
    return f"http://{f'[{name}]' if ':' in name else name}:{port}/"


def _loopback(host: str) -> bool:
    import ipaddress

    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


@contextlib.asynccontextmanager
async def _console(
    lab: Lab,
    toolset: Toolset,
    *,
    host: str,
    port: int,
    backend_factory: Callable[[], ModelBackend] | None,
    unavailable: str,
    limits: AgentLimits | None,
    instructions: str,
    remedies: Sequence[str] = (),
    mcp_app: Any = None,
    extra_hosts: Sequence[str] = (),
    automations: AutomationStore | None = None,
    public_url: str | None = None,
) -> AsyncIterator[tuple[ConsoleInfo, str]]:
    """Host the operator console in this process; ``console.json`` exists while it runs."""
    _require("The operator console", ("starlette", "web"), ("uvicorn", "web"))
    from labmux.web import ConsoleServer, create_app, create_token, default_allowed_hosts

    token = create_token()
    app = create_app(
        lab,
        toolset,
        operator_token=token,
        backend_factory=backend_factory,
        chat_unavailable_reason=unavailable,
        chat_unavailable_remedies=remedies,
        allowed_hosts=[*default_allowed_hosts(host, port), *(f"{h}:{port}" for h in extra_hosts)],
        mcp_app=mcp_app,
        agent_limits=limits,
        extra_instructions=instructions,
        automations=automations,
        public_url=public_url,
    )
    server = ConsoleServer(app, host=host, port=port)
    info = await server.start()
    file: Path | None = None
    try:
        file = _write_console_file(lab.state_dir, info.url, token, public_url=public_url)
        yield info, token
    finally:
        try:
            await server.stop()
        finally:
            _remove_console_file(file)


def _client_token(state_dir: Path | None, *, rotate: bool) -> tuple[str, Path | None]:
    """The MCP client token: created once and kept in ``<state_dir>/mcp-client-token`` (0600)."""
    from labmux.safety.lock import private_file

    if state_dir is None:
        return secrets.token_urlsafe(32), None
    file = state_dir / CLIENT_TOKEN_FILE
    if not rotate:
        with contextlib.suppress(OSError):
            token = file.read_text(encoding="ascii").strip()
            if len(token) >= 32 and all(33 <= ord(c) <= 126 for c in token):
                return token, file
    token = secrets.token_urlsafe(32)
    _private_dir(state_dir)
    temporary = state_dir / f".{CLIENT_TOKEN_FILE}.{os.getpid()}.tmp"
    fd = private_file(temporary)
    with contextlib.suppress(OSError):
        os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(token + "\n")
    os.replace(temporary, file)
    return token, file


def _lab_banner(io: _Io, lab: Lab, command: str) -> None:
    kind = "SIMULATED - no real hardware" if lab.simulated else "REAL HARDWARE"
    io.note(f'labmux {command} - lab "{_one_line(lab.name, 120)}" - {kind} - {len(lab.devices)} device(s)')


# -- commands: getting started ---------------------------------------------------------------------


def _write_file(path: Path, text: str) -> bool:
    """Write ``path`` (creating its directory); ``True`` if it is in the working directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path.parent.resolve() == Path.cwd().resolve()


def _file_size(path: Path) -> int | None:
    try:
        return path.stat().st_size
    except OSError:
        return None


async def _cmd_init(ns: argparse.Namespace, io: _Io) -> int:
    import importlib.resources

    target_dir = Path(ns.dir)
    target = target_dir / DEFAULT_CONFIG
    if target.exists() and not ns.force:
        raise ConfigurationError(
            f"{target} exists already; it was left as it is",
            hint="Use it ('labmux check'), choose another directory, or pass --force to overwrite it.",
        )
    try:
        template = (
            importlib.resources.files("labmux.templates")
            .joinpath("demo_lab.yaml")
            .read_text(encoding="utf-8")
        )
    except (FileNotFoundError, ModuleNotFoundError, OSError) as exc:
        raise ConfigurationError(
            "the demo configuration is missing from this installation of labmux (labmux/templates/demo_lab.yaml)",
            hint="Reinstall labmux (pip install --force-reinstall labmux); a source checkout needs "
            "'pip install -e .'.",
        ) from exc
    config = "" if _write_file(target, template) else f" -c {target}"
    io.say(f"Wrote {target}: a bench of simulated instruments; nothing touches real hardware.")
    io.say("")
    io.say("Next:")
    io.say(f"  labmux check{config}    # validate it and run the drivers' checks")
    io.say(f"  labmux chat{config}     # talk to the lab (needs a model; see 'labmux chat --help')")
    io.say(f"  labmux serve{config}    # the operator console in your browser")
    return EXIT_OK


# -- commands: looking at a lab --------------------------------------------------------------------


async def _cmd_devices(ns: argparse.Namespace, io: _Io) -> int:
    from labmux.config import UnbuiltDevice

    lab, _config, _path = _build(ns, io, strict=False)
    rows: list[dict[str, Any]] = []
    for device in lab.devices.values():
        cls = type(device)
        row: dict[str, Any] = {
            "id": device.id,
            "name": device.name,
            "driver": device.driver_name,
            "vendor": cls.vendor,
            "model": cls.model,
            "maturity": cls.maturity.value,
            "simulated": device.simulated,
            "stands_in_for": device.stands_in_for(),
            "capabilities": sorted(device.capabilities),
        }
        if isinstance(device, UnbuiltDevice):  # its plugin did not load: listed, and why
            row["cannot_be_built"] = device.reason
        rows.append(row)
    if ns.json:
        io.json({"lab": lab.name, "simulated": lab.simulated, "devices": rows})
        return EXIT_OK
    kind = "SIMULATED - no real hardware" if lab.simulated else "REAL HARDWARE"
    io.say(f'Lab "{_one_line(lab.name)}" - {kind} - {len(rows)} device(s)')
    for row in rows:
        maker = " ".join(_one_line(x, 60) for x in (row["vendor"], row["model"]) if x)
        io.say("")
        kind = _kind(row["simulated"], row["maturity"], row["stands_in_for"])
        if "cannot_be_built" in row:
            kind = "CANNOT BE BUILT, out of service"
        io.say(f"{row['id']}  {_one_line(row['name'], 100)}  [{kind}]")
        io.say(f"  driver: {_one_line(row['driver'], 120)}" + (f" ({maker})" if maker else ""))
        if "cannot_be_built" in row:
            io.say(f"  problem: {_one_line(row['cannot_be_built'], 1000)}")
            continue
        io.say(f"  capabilities: {', '.join(row['capabilities']) or '(none)'}")
    return EXIT_OK


def _kind(simulated: bool, maturity: str, stands_in_for: Mapping[str, Any] | None = None) -> str:
    """``simulated``, ``simulated by its emulator, experimental driver``, ``REAL, experimental driver``.

    A simulation is never shown as more mature than the driver it stands in
    for: a generic twin of an experimental driver (whose own class is a
    simulation) is ``simulated by a generic twin, experimental driver``, as an
    approval for it says (:meth:`labmux.device.Device.stands_in_for`).
    """
    if stands_in_for and stands_in_for.get("maturity") not in (None, "simulated"):
        by = {"twin": "a generic twin", "emulator": "its emulator"}.get(
            str(stands_in_for.get("by")), "itself"
        )
        return f"simulated by {by}, {_one_line(stands_in_for['maturity'], 40)} driver"
    if maturity == "simulated":
        return "simulated"
    return f"{'simulated' if simulated else 'REAL'}, {maturity} driver"


def _schema_words(node: Mapping[str, Any]) -> str:
    """A parameter's JSON Schema in a few words: type, unit, range, choices."""
    branches = [b for b in node.get("anyOf", [node]) if isinstance(b, Mapping)]
    words = []
    for branch in branches:
        kind = branch.get("type", "")
        if kind == "null":
            continue
        text = str(kind or "value")
        if "enum" in branch:
            text = "one of " + ", ".join(json.dumps(v) for v in branch["enum"])
        elif "const" in branch:
            text = json.dumps(branch["const"])
        words.append(text)
    out = " or ".join(words) or "value"
    unit = node.get("x-unit")
    if isinstance(unit, str) and unit and unit != "1":
        out += f" [{unit}]"
    return out


async def _cmd_describe(ns: argparse.Namespace, io: _Io) -> int:
    from labmux.config import UnbuiltDevice

    lab, _config, _path = _build(ns, io, strict=False)
    data = lab.describe_device(ns.device)
    device = lab.device(ns.device)
    if isinstance(device, UnbuiltDevice):
        # Nothing to describe: say why, as an error (the others can still be described).
        raise ConfigurationError(
            f"device {device.id!r} could not be built: {device.reason}",
            hint="Correct the lab configuration or install the plugin it names; 'labmux devices' "
            "lists the devices that could be built.",
        )
    if ns.json:
        io.json(data)
        return EXIT_OK
    kind = _kind(bool(data.get("simulated")), str(data.get("maturity")), data.get("stands_in_for"))
    io.say(f"{device.id}  {_one_line(data.get('name', ''))}  [{kind}]")
    io.say(f"driver: {_one_line(data.get('driver', ''))}")
    if data.get("connect_effects"):
        # What connecting does to the instrument (homing, writing settings), as its driver declares it.
        io.say(f"connecting: {_one_line(data['connect_effects'], 300)}")
    if data.get("description"):
        io.say(f"  {_one_line(data['description'], 600)}")
    if data.get("notes"):
        io.say(f"notes: {_one_line(data['notes'], 1000)}")
    io.say(f"capabilities: {', '.join(sorted(data.get('capabilities', {}))) or '(none)'}")
    io.say("")
    io.say("commands:")
    for name, command in sorted(data.get("commands", {}).items()):
        flags = [f"risk {command.get('risk')}"]
        flags += [flag for flag in ("long_running", "cancellable", "stop", "opt_in") if command.get(flag)]
        io.say(f"  {name}  ({', '.join(flags)})")
        summary = str(command.get("description", "")).strip().split("\n")[0]
        if summary:
            io.say(f"      {_one_line(summary, 200)}")
        spec = device.command_spec(name)
        ranges = spec.ranges()
        params = command.get("params", {})
        required = set(params.get("required", []))
        for param, node in params.get("properties", {}).items():
            words = _schema_words(node)
            line = f"      {param}: {words}"
            # The choices of an enum are in the schema's words already; list them once.
            if param in ranges and not (ranges[param].startswith("one of") and "one of" in words):
                line += f", {ranges[param]}"
            if param not in required:
                line += (
                    f", optional (default {json.dumps(node.get('default'))})"
                    if "default" in node
                    else ", optional"
                )
            io.say(line)
        for escalation in command.get("escalations", []):
            io.say(
                f"      risk rises to {escalation.get('risk')}: {_one_line(escalation.get('reason', ''), 200)}"
            )
        for check in command.get("checks", []):
            io.say(f"      operator check: {_one_line(check, 200)}")
    io.say("")
    io.say("properties:")
    for name, prop in sorted(data.get("properties", {}).items()):
        io.say(f"  {name}: {_schema_words(prop.get('schema', {}))}")
        summary = str(prop.get("description", "")).strip().split("\n")[0]
        if summary:
            io.say(f"      {_one_line(summary, 200)}")
    return EXIT_OK


async def _cmd_plugins(ns: argparse.Namespace, io: _Io) -> int:
    from labmux.registry import GROUPS, registry

    groups = [ns.group] if ns.group else list(GROUPS)
    for group in groups:
        if group not in GROUPS:
            raise UsageError(f"there is no plugin group {group!r}; the groups are: {', '.join(GROUPS)}")
    out: dict[str, list[dict[str, Any]]] = {}
    for group in groups:
        entries = []
        for plugin in registry.plugins(group):
            entry: dict[str, Any] = {"name": plugin.name, "origin": plugin.origin, "target": plugin.target}
            try:
                plugin.load()
                entry["ok"] = True
            except LabmuxError as exc:
                entry["ok"] = False
                entry["error"] = exc.message + (f" ({exc.hint})" if exc.hint else "")
            except Exception as exc:  # a broken plugin is listed, not fatal
                entry["ok"] = False
                entry["error"] = f"{type(exc).__name__}: {exc}"
            entries.append(entry)
        out[group] = entries
    if ns.json:
        io.json({"groups": out, "problems": list(registry.problems)})
        return EXIT_OK
    for group, entries in out.items():
        io.say(f"{group} ({len(entries)}):")
        for entry in entries:
            origin = "built in" if entry["origin"] == "labmux" else f"from {entry['origin']}"
            status = "" if entry["ok"] else f"  CANNOT BE LOADED: {_one_line(entry['error'], 400)}"
            io.say(f"  {entry['name']}  ({origin}){status}")
        io.say("")
    for problem in registry.problems:
        io.say(f"problem: {_one_line(problem, 400)}")
    return EXIT_OK


def _spec_documents() -> dict[str, Any]:
    """The standard as documents: ``{relative file name: JSON value}``."""
    from labmux.capabilities import STANDARD
    from labmux.capability import capability_spec
    from labmux.config import config_json_schema
    from labmux.declarative import driver_json_schema
    from labmux.lab import Lab
    from labmux.model import SPEC_VERSION
    from labmux.tools import Toolset

    docs: dict[str, Any] = {}
    ids = []
    for cap in STANDARD:
        cap_cls: type = cap
        spec = capability_spec(cap_cls)
        ids.append(spec.id)
        docs[f"capabilities/{spec.id}.json"] = spec.to_dict()
    tools = Toolset(Lab("spec")).specs()
    docs["tools.json"] = {
        "labmux": SPEC_VERSION,
        "tools": [dataclasses.asdict(tool) for tool in tools],
    }
    docs["config.schema.json"] = config_json_schema()
    docs["driver.schema.json"] = driver_json_schema()
    docs["index.json"] = {
        "labmux": SPEC_VERSION,
        "spec_version": SPEC_VERSION,
        "generator": f"labmux {__version__}",
        "capabilities": sorted(ids),
        "documents": sorted([*docs, "index.json"]),
    }
    return docs


def _dumps(value: Any) -> str:
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


async def _cmd_spec(ns: argparse.Namespace, io: _Io) -> int:
    if ns.capability:
        from labmux.capability import capability_spec
        from labmux.declarative import capability_outline
        from labmux.scaffold import capability_class

        if ns.json:
            io.json(capability_spec(capability_class(ns.capability)).to_dict())
        else:
            io.say(capability_outline(ns.capability).rstrip())
        return EXIT_OK
    docs = _spec_documents()
    if ns.out:
        root = Path(ns.out)
        for name, value in sorted(docs.items()):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(_dumps(value), encoding="utf-8")
        if not ns.json:
            io.say(f"Wrote {len(docs)} documents to {root} (index: {root / 'index.json'}).")
    if ns.json:
        io.say(_dumps(docs).rstrip())
        return EXIT_OK
    if not ns.out:
        index = docs["index.json"]
        io.say(f"labmux standard, version {index['spec_version']}: {len(index['capabilities'])} capabilities")
        for cap_id in index["capabilities"]:
            title = docs[f"capabilities/{cap_id}.json"]["title"]
            io.say(f"  {cap_id}  ({title})")
        io.say("")
        io.say(
            "'labmux spec CAPABILITY' outlines one; '--out DIR' writes every document; '--json' prints them."
        )
    return EXIT_OK


# -- commands: checking ----------------------------------------------------------------------------


def _parse_options(items: Sequence[str]) -> dict[str, Any]:
    import yaml

    options: dict[str, Any] = {}
    for item in items:
        key, sep, raw = item.partition("=")
        if not sep or not key.strip():
            raise UsageError(f"--option {item!r} is not KEY=VALUE")
        try:
            options[key.strip()] = yaml.safe_load(raw) if raw.strip() else ""
        except yaml.YAMLError:
            options[key.strip()] = raw
    return options


def _missing_options(cls: type, options: Mapping[str, Any]) -> list[str]:
    fields = getattr(getattr(cls, "Options", None), "model_fields", {})
    return sorted(name for name, info in fields.items() if info.is_required() and name not in options)


async def _check_class(cls: type, *, options: Mapping[str, Any], label: str) -> dict[str, Any]:
    """Everything that can be checked about a driver class without hardware."""
    from labmux.scaffold import unfinished_members
    from labmux.testing import check_driver

    result: dict[str, Any] = {"driver": label, "ok": True, "findings": [], "checks": [], "unfinished": []}
    missing = _missing_options(cls, options)
    if missing:
        result["ok"] = False
        result["missing_options"] = missing
        result["findings"].append(
            {
                "level": "error",
                "where": label,
                "message": f"the driver needs options that were not given: {', '.join(missing)}; "
                f"pass them with --option, e.g. --option {missing[0]}=...",
            }
        )
        return result
    report = await check_driver(cls, options=dict(options))
    result["findings"] = [{"level": f.level, "where": f.where, "message": f.message} for f in report.findings]
    result["exercised"] = list(report.exercised)
    result["not_exercised"] = list(report.not_exercised)
    result["simulated"] = report.simulated
    result["ok"] = report.ok
    from labmux.declarative import DeclarativeDevice, run_checks

    if isinstance(cls, type) and issubclass(cls, DeclarativeDevice):
        checks = await run_checks(cls)
        result["checks"] = [
            {"label": c.label, "passed": c.passed, "problems": list(c.problems), "text": str(c)}
            for c in checks
        ]
        if any(not c.passed for c in checks):
            result["ok"] = False
        result["definition_warnings"] = list(getattr(cls, "definition_warnings", ()))
    unfinished = unfinished_members(cls)
    if unfinished:
        result["unfinished"] = unfinished
        result["ok"] = False
    return result


def _print_check(io: _Io, result: Mapping[str, Any], *, verbose: bool) -> None:
    verdict = "ok" if result["ok"] else "PROBLEMS"
    io.say(f"{result['driver']}: {verdict}")
    for finding in result["findings"]:
        io.say(
            f"  {finding['level']}: {_one_line(finding['where'], 200)}: {_one_line(finding['message'], 1000)}"
        )
    for warning in result.get("definition_warnings", ()):
        io.say(f"  warning: {_one_line(warning, 1000)}")
    for check in result.get("checks", ()):
        io.say(f"  {_one_line(check['text'], 1000)}")
    if result.get("unfinished"):
        io.say(f"  unfinished (still raise NotImplementedError): {', '.join(result['unfinished'])}")
    if not verbose:
        return
    if result.get("exercised"):
        io.say(f"  exercised on the simulation: {', '.join(result['exercised'])}")
    if result.get("not_exercised"):
        io.say(f"  not exercised (they act; give parameters in a test): {', '.join(result['not_exercised'])}")


def _resolve_targets(ref: str) -> list[tuple[str, type]]:
    """The driver classes named by ``--driver``: a registered name, ``module:Class``, a .py or .yaml file."""
    from labmux.device import Device
    from labmux.registry import load_python_file, resolve_driver

    # The drive of a Windows path (C:\drivers\x.py) is part of the file's name, not ':Class'.
    rest = os.path.splitdrive(ref)[1]
    if rest.endswith(".py") and ":" not in rest:
        path = Path(ref).expanduser()
        if not path.is_file():
            raise ConfigurationError(f"there is no file {path}", hint="Check the path to the driver module.")
        module = load_python_file(path)
        found = [
            (f"{ref}:{name}", obj)
            for name, obj in vars(module).items()
            if isinstance(obj, type) and issubclass(obj, Device) and obj.__module__ == module.__name__
        ]
        if not found:
            raise ConfigurationError(
                f"{path} defines no driver (no subclass of labmux.Device)",
                hint="Name the class: --driver path/to/driver.py:ClassName.",
            )
        return found
    if ref.lower().endswith((".yaml", ".yml")) and not Path(ref).expanduser().is_file():
        raise ConfigurationError(
            f"there is no file {Path(ref).expanduser()}", hint="Check the path to the driver file."
        )
    return [(ref, resolve_driver(ref, base_dir=Path.cwd()))]


async def _confirm_real(io: _Io, ns: argparse.Namespace, real: Mapping[str, str]) -> None:
    """Ask before connecting real instruments: ``real`` is ``{device id: its driver's connect_effects}``.

    Connecting runs each driver's connect sequence, and for some instruments
    that acts (a robot that homes its axes, a pump that is sent its
    settings).  What a driver declares about it is shown, and nothing is
    claimed about a driver that declares nothing.
    """
    if not real or ns.yes:
        return
    text = (
        f"This connects to {len(real)} real instrument(s) ({', '.join(real)}): their ports are opened, "
        "each is asked to identify itself, and its properties are read once."
    )
    effects = [f"{device_id} - {_one_line(what, 300)}" for device_id, what in real.items() if what]
    if effects:
        text += " Connecting also acts on some of them: " + "; ".join(effects) + "."
    else:
        text += " None of their drivers declares that connecting does more (connect_effects)."
    if not _terminal():
        raise ConfigurationError(
            text.replace("This connects", "--connect would connect"),
            hint="Pass --yes to confirm that this is what you want.",
        )
    io.note(text)
    answer = await io.ask("Connect now? [y/N] ")
    if (answer or "").strip().lower() not in ("y", "yes"):
        raise ConfigurationError("nothing was connected", hint="Run again and answer y, or pass --yes.")


async def _connect_and_read(lab: Lab, io: _Io, ns: argparse.Namespace) -> list[dict[str, Any]]:
    """Start ``lab`` (connecting for real), identify and read each device once, close it.  No command is sent."""
    from labmux.model import DeviceState

    rows: list[dict[str, Any]] = []
    await _start(lab, io, report=False)
    try:
        status = lab.status().get("devices") or {}
        for device in lab.devices.values():
            row: dict[str, Any] = {
                "id": device.id,
                "driver": device.driver_name,
                "simulated": device.simulated,
                "state": device.state.value,
            }
            connection = (status.get(device.id) or {}).get("connection")
            if connection:  # held back: the emergency stop is engaged
                row["connection"] = connection
            if device.identity:
                row["identity"] = device.identity
            if device.last_error:
                row["error"] = device.last_error
            if device.state is not DeviceState.ERROR and device.state is not DeviceState.DISCONNECTED:
                try:
                    row["properties"] = await lab.read(device.id)
                except LabmuxError as exc:
                    row["read_error"] = exc.to_dict()
            rows.append(row)
    finally:
        await lab.close()  # nothing was started, so nothing is left running
    return rows


def _print_connected(io: _Io, rows: Sequence[Mapping[str, Any]]) -> None:
    for row in rows:
        where = "simulated" if row["simulated"] else "REAL"
        if row.get("connection"):
            io.say(
                f"{row['id']} [{where}, {row['driver']}]: {_one_line(row['connection'])} (reset it to connect)"
            )
        else:
            io.say(f"{row['id']} [{where}, {row['driver']}]: {row['state']}")
        if row.get("identity"):
            io.say(f"  identity: {_one_line(json.dumps(row['identity'], default=str), 500)}")
        if row.get("error"):
            error = row["error"]
            io.say(f"  OUT OF SERVICE: {_one_line(error.get('message', ''), 500)}")
            if error.get("hint"):
                io.say(f"  hint: {_one_line(error['hint'], 500)}")
        if row.get("read_error"):
            io.say(f"  could not read: {_one_line(row['read_error'].get('message', ''), 500)}")
        for name, entry in sorted((row.get("properties") or {}).items()):
            io.say(f"  {name} = {_value_text(entry)}")


def _unready(row: Mapping[str, Any]) -> bool:
    """Whether a device of ``check --connect`` is out of service or was not connected at all."""
    return bool(row.get("error") or row.get("connection"))


def _value_text(entry: Mapping[str, Any]) -> str:
    if "error" in entry:
        error = entry["error"]
        return "ERROR: " + _one_line(error.get("message", "") if isinstance(error, Mapping) else error, 300)
    value = entry.get("value")
    text = json.dumps(value, ensure_ascii=False, default=str) if not isinstance(value, str) else value
    unit = entry.get("unit")
    # No unit after "null": there is no value for it to qualify.
    return _one_line(text, 300) + (f" {unit}" if unit and unit != "1" and value is not None else "")


async def _cmd_check(ns: argparse.Namespace, io: _Io) -> int:
    if ns.driver:
        return await _check_drivers(ns, io)
    if ns.option:
        raise UsageError("--option applies to --driver; a lab configuration gives options per device")
    return await _check_config(ns, io)


async def _check_drivers(ns: argparse.Namespace, io: _Io) -> int:
    options = _parse_options(ns.option or [])
    results: list[dict[str, Any]] = []
    load_errors: list[dict[str, Any]] = []
    classes: list[tuple[str, type]] = []
    for ref in ns.driver:
        try:
            classes += _resolve_targets(ref)
        except ConfigurationError as exc:
            load_errors.append({"driver": ref, "error": exc.message, "hint": exc.hint})
    for label, cls in classes:
        results.append(await _check_class(cls, options=options, label=label))
    connected: list[dict[str, Any]] = []
    if ns.connect and classes:
        connected = await _connect_drivers(ns, io, classes)
    ok = not load_errors and all(r["ok"] for r in results) and not any(_unready(row) for row in connected)
    if ns.json:
        io.json({"ok": ok, "drivers": results, "load_errors": load_errors, "connected": connected})
        return EXIT_OK if ok else EXIT_ERROR
    for error in load_errors:
        io.say(f"{error['driver']}: CANNOT BE LOADED")
        for line in str(error["error"]).splitlines():
            io.say(f"  {line}")
        if error.get("hint"):
            io.say(f"  hint: {error['hint']}")
    for result in results:
        _print_check(io, result, verbose=True)
    if connected:
        io.say("")
        _print_connected(io, connected)
    io.say("")
    io.say("All checks passed." if ok else "Not ready: see the problems above.")
    return EXIT_OK if ok else EXIT_ERROR


async def _connect_drivers(
    ns: argparse.Namespace, io: _Io, classes: Sequence[tuple[str, type]]
) -> list[dict[str, Any]]:
    """``check --driver X --connect``: connect the devices of the lab configuration that use these drivers."""
    from labmux.config import build_lab
    from labmux.registry import resolve_driver

    config, path = _load(ns)
    base = path.resolve().parent
    wanted = {cls for _, cls in classes}
    refs = {ref for ref, _ in classes} | set(ns.driver)
    chosen = {}
    for device_id, cfg in config.devices.items():
        if not cfg.enabled:
            continue
        if cfg.driver in refs:
            chosen[device_id] = cfg
            continue
        with contextlib.suppress(LabmuxError):
            if resolve_driver(cfg.driver, base_dir=base) in wanted:
                chosen[device_id] = cfg
    if not chosen:
        raise ConfigurationError(
            f"no device in {path} uses {', '.join(ns.driver)}",
            hint="Add the instrument to the lab configuration (driver and transport) first.",
        )
    simulate = bool(ns.simulate)
    real = {
        d: str(getattr(resolve_driver(cfg.driver, base_dir=base), "connect_effects", "") or "")
        for d, cfg in chosen.items()
        if not (cfg.simulate or simulate)
    }
    await _confirm_real(io, ns, real)
    # Only these devices, and no standing approvals or interlocks that name others: no command is sent.
    policy = config.safety.model_copy(update={"allow": [], "deny": [], "interlocks": [], "rules": []})
    sub = config.model_copy(update={"devices": chosen, "safety": policy})
    lab = build_lab(sub, simulate=simulate, base_dir=base)
    return await _connect_and_read(lab, io, ns)


async def _check_config(ns: argparse.Namespace, io: _Io) -> int:
    from labmux.config import build_lab
    from labmux.registry import resolve_driver

    config, path = _load(ns)
    base = path.resolve().parent
    simulate = bool(ns.simulate)
    lab = build_lab(config, simulate=simulate, base_dir=base)
    results: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for device_id, cfg in config.devices.items():
        if not cfg.enabled:
            continue
        key = (cfg.driver, json.dumps(cfg.options, sort_keys=True, default=str))
        if key in seen:
            continue
        seen.add(key)
        cls = resolve_driver(cfg.driver, base_dir=base)
        label = cfg.driver if cfg.driver != device_id else device_id
        results.append(await _check_class(cls, options=cfg.options, label=f"{label} (device {device_id})"))
    agent = _agent_problems(config)
    connected: list[dict[str, Any]] = []
    if ns.connect:
        real = {d.id: type(d).connect_effects for d in lab.devices.values() if not d.simulated}
        await _confirm_real(io, ns, real)
        connected = await _connect_and_read(lab, io, ns)
    ok = all(r["ok"] for r in results) and not any(_unready(row) for row in connected) and not agent
    if ns.json:
        io.json(
            {
                "ok": ok,
                "config": str(path),
                "lab": lab.name,
                "simulated": lab.simulated,
                "warnings": list(lab.warnings),
                "agent_problems": agent,
                "drivers": results,
                "connected": connected,
            }
        )
        return EXIT_OK if ok else EXIT_ERROR
    kind = "SIMULATED - no real hardware" if lab.simulated else "REAL HARDWARE"
    verdict = "valid" if not agent else "PROBLEMS in the agent section"
    io.say(f'{path}: {verdict}. Lab "{_one_line(lab.name)}" - {kind} - {len(lab.devices)} device(s).')
    for problem in agent:
        io.say(f"error: {_one_line(problem, 2000)}")
    for warning in lab.warnings:
        io.say(f"warning: {_one_line(warning, 2000)}")
    io.say("")
    for result in results:
        _print_check(io, result, verbose=False)
    if connected:
        io.say("")
        _print_connected(io, connected)
    io.say("")
    io.say("All checks passed." if ok else "Not ready: see the problems above.")
    return EXIT_OK if ok else EXIT_ERROR


# -- commands: operating a lab ---------------------------------------------------------------------


async def _cmd_chat(ns: argparse.Namespace, io: _Io) -> int:
    from labmux.chat import run_chat
    from labmux.tools import Toolset

    config, _path = _load(ns)
    limits = _limits(config)
    factory = _backend_factory(config, ns)
    host = config.server.host
    public_url = _public_url(ns, config) if ns.console is not None else None
    if ns.console is not None and not _loopback(host):
        raise ConfigurationError(
            f"the console of 'labmux chat' listens on this computer only, but server.host is {host!r}",
            hint="Use 'labmux serve --allow-remote' to serve the console on a network.",
        )
    lab, _config, _path = _build(ns, io)
    operator = _operator(ns)
    await _start(lab, io)
    try:
        toolset = Toolset(lab)
        async with contextlib.AsyncExitStack() as stack:
            if ns.console is not None:
                info, token = await stack.enter_async_context(
                    _console(
                        lab,
                        toolset,
                        host=host,
                        port=ns.console,
                        backend_factory=factory,
                        unavailable="",
                        limits=limits,
                        instructions=config.agent.instructions,
                        automations=_automation_store(_path),
                        public_url=public_url,
                    )
                )
                _note_public_url(io, public_url)
                io.note(f"Operator console: {_sign_in_url(public_url or info.url, token)}")
                io.note("  This link signs you in; it is shown only here. 'labmux console' opens it again.")
            return await run_chat(
                lab,
                toolset,
                factory,
                operator=operator,
                prompt=ns.prompt,
                out=io.out,
                err=io.err,
                limits=limits,
                extra_instructions=config.agent.instructions,
                show_thinking=ns.show_thinking,
                automations=_automation_store(_path),
            )
    finally:
        await lab.close()  # run_chat has dealt with the jobs that were left


async def _cmd_serve(ns: argparse.Namespace, io: _Io) -> int:
    from labmux.tools import Toolset

    config, _path = _load(ns)
    host = ns.host or config.server.host
    port = ns.port if ns.port is not None else config.server.port
    public_url = _public_url(ns, config)
    if not _loopback(host) and not ns.allow_remote:
        raise ConfigurationError(
            f"refusing to serve the console on {host}, which other computers can reach",
            hint="Use --host 127.0.0.1 (this computer only), or pass --allow-remote if the network is one "
            "you trust: labmux provides no TLS.",
        )
    web = (("starlette", "web"), ("uvicorn", "web"))
    if ns.mcp:
        _require("'labmux serve --mcp'", *web, ("mcp", "mcp"))
    else:
        _require("'labmux serve'", *web)
    limits = _limits(config)
    factory: Callable[[], ModelBackend] | None = None
    unavailable = ""
    remedies: list[str] = []
    if ns.no_chat:
        unavailable = "The console was started with --no-chat."
        remedies = ["Start 'labmux serve' again without --no-chat."]
    else:
        try:
            factory = _backend_factory(config, ns)
        except LabmuxError as exc:
            # The page shows the reason and what to do about exactly that (the backend's own hint).
            unavailable = exc.message
            remedies = [exc.hint] if exc.hint else []
            io.note(
                f"warning: the browser chat is not available: {unavailable}"
                + (f" ({exc.hint})" if exc.hint else "")
            )
    lab, _config, _path = _build(ns, io)
    operator = _operator(ns)
    io.watching = True
    await _start(lab, io)
    try:
        toolset = Toolset(lab)
        mcp_app = None
        token_file: Path | None = None
        # The console's address as a person opens it, known once it listens (--port 0 picks a port).
        reachable: dict[str, str] = {}
        if ns.mcp:
            from labmux.mcp_server import http_app

            client_token, token_file = _client_token(lab.state_dir, rotate=ns.rotate_client_token)
            mcp_hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
            if not _loopback(host):
                mcp_hosts += [f"{host}:*", *(f"{h}:*" for h in ns.allowed_host or [])]
            mcp_app = http_app(
                toolset, token=client_token, allowed_hosts=mcp_hosts, console_url=lambda: reachable.get("url")
            )
        async with _console(
            lab,
            toolset,
            host=host,
            port=port,
            backend_factory=factory,
            unavailable=unavailable,
            remedies=remedies,
            limits=limits,
            instructions=config.agent.instructions,
            mcp_app=mcp_app,
            extra_hosts=ns.allowed_host or (),
            automations=_automation_store(_path),
            public_url=public_url,
        ) as (info, token):
            reachable["url"] = _reachable_url(host, info.port, ns.allowed_host or ())
            _lab_banner(io, lab, "serve")
            if not _loopback(host):
                io.note("")
                io.note(
                    f"WARNING: the console listens on {host}:{info.port} and can be reached from other computers."
                )
                io.note(
                    "WARNING: labmux does not provide TLS: the token and everything else cross the network "
                    "unencrypted. Anyone who can reach this port and obtain the token controls the lab - "
                    "commands, approvals, the emergency stop. Use it only on a network you trust, or put a "
                    "TLS-terminating proxy in front."
                )
                io.note("")
            _note_public_url(io, public_url)
            link = _sign_in_url(public_url or info.url, token)
            io.note(f"Operator console: {link}")
            io.note("  This link signs you in; it is shown only here. 'labmux console' opens it again.")
            if mcp_app is not None:
                endpoint = f"{info.url}/mcp"
                where = (
                    str(token_file)
                    if token_file is not None
                    else "(not stored: this lab has no state directory)"
                )
                io.note(f"MCP endpoint: {endpoint}")
                io.note(f"  Client token: in {where} (--rotate-client-token replaces it).")
                io.note("  Client configuration (check the exact syntax in your client's documentation):")
                snippet = {
                    "mcpServers": {
                        "labmux": {
                            "type": "http",
                            "url": endpoint,
                            "headers": {"Authorization": "Bearer <the contents of the client token file>"},
                        }
                    }
                }
                io.note("  " + json.dumps(snippet))
            io.note("Press Ctrl-C to stop serving.")
            if ns.open:
                _open_in_browser(io, link, info.url)
            await io.stop.wait()
        io.note("Stopping: the console is closed.")
        await _leave(lab, io, operator=operator, command="serve", ask=_terminal())
    finally:
        await lab.close()
    return EXIT_OK


async def _cmd_mcp(ns: argparse.Namespace, io: _Io) -> int:
    import logging

    from labmux.tools import Toolset

    if not logging.getLogger().handlers:
        logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
    config, _path = _load(ns)
    if ns.console is not None:
        _require("'labmux mcp --console'", ("mcp", "mcp"), ("starlette", "web"), ("uvicorn", "web"))
    else:
        _require("'labmux mcp'", ("mcp", "mcp"))
    host = config.server.host
    public_url = _public_url(ns, config) if ns.console is not None else None
    if ns.console is not None and not _loopback(host):
        raise ConfigurationError(
            f"the console of 'labmux mcp' listens on this computer only, but server.host is {host!r}",
            hint="Use 'labmux serve --mcp --allow-remote' to serve on a network.",
        )
    from labmux.mcp_server import run_stdio

    lab, _config, _path = _build(ns, io)
    operator = _operator(ns)
    io.watching = True
    await _start(lab, io)
    try:
        toolset = Toolset(lab)
        async with contextlib.AsyncExitStack() as stack:
            console_url: str | None = None
            if ns.console is not None:
                info, token = await stack.enter_async_context(
                    _console(
                        lab,
                        toolset,
                        host=host,
                        port=ns.console,
                        backend_factory=None,
                        unavailable="This console belongs to 'labmux mcp'; the MCP client is the chat.",
                        remedies=[
                            "To chat in the browser, start the lab with 'labmux serve' instead (with --mcp, "
                            "MCP clients can still connect to it)."
                        ],
                        limits=None,
                        instructions="",
                        automations=_automation_store(_path),
                        public_url=public_url,
                    )
                )
                console_url = f"{(public_url or info.url).rstrip('/')}/"
                _note_public_url(io, public_url)
                io.note(f"Operator console: {_sign_in_url(public_url or info.url, token)}")
                io.note("  This link signs you in; it is shown only here. 'labmux console' opens it again.")
            await _until_stopped(io, run_stdio(toolset, actor=ns.actor, console_url=console_url))
        await _leave(lab, io, operator=operator, command="mcp", ask=False)
    finally:
        await lab.close()
    return EXIT_OK


async def _cmd_console(ns: argparse.Namespace, io: _Io) -> int:
    config, path = _load(ns)
    state = _state_dir(config, path, bool(ns.simulate))
    console = _running_console(state)
    if console is None:
        held = _lock_holder(state)
        raise ConfigurationError(
            "the lab is operated by a labmux process without a console"
            if held
            else "no labmux process is running this lab, so there is no console to open",
            hint="Start the lab with 'labmux serve' (or 'labmux chat --console', 'labmux mcp --console').",
        )
    public = console.get("public_url")
    link = _sign_in_url(public if isinstance(public, str) and public else console["url"], console["token"])
    if ns.print:
        io.say(link)
        return EXIT_OK
    if not _open_in_browser(io, link, console["url"]):
        io.say(link)
    return EXIT_OK


def _open_in_browser(io: _Io, link: str, url: str) -> bool:
    """Open the sign-in ``link`` in a browser, and say whether that worked (``labmux console``, ``serve --open``)."""
    import webbrowser

    opened = False
    with contextlib.suppress(Exception):
        opened = bool(webbrowser.open(link))
    if opened:
        io.note(f"Opened the console of the running lab ({url}/) in your browser.")
    else:
        io.note("No browser could be opened here: open the sign-in link above (or below) yourself.")
    return opened


def _parse_params(items: Sequence[str]) -> dict[str, Any]:
    params: dict[str, Any] = {}
    given: dict[str, str] = {}
    for item in items:
        name, sep, raw = item.partition("=")
        if not sep or not name:
            raise UsageError(f"{item!r} is not name=value (e.g. speed_rpm=300)")
        if name in given:  # which one was meant?  Never use the last one silently.
            raise UsageError(
                f"{_one_line(name, 80)} is given twice ({_one_line(given[name], 80)} and {_one_line(raw, 80)})"
            )
        given[name] = raw
        try:
            params[name] = json.loads(raw)
        except ValueError:
            params[name] = raw
    return params


async def _cmd_call(ns: argparse.Namespace, io: _Io) -> int:
    from labmux.chat import required_answer, terminal_approver
    from labmux.jobs import JobState

    params = _parse_params(ns.params)
    lab, _config, _path = _build(ns, io)
    lab.device(ns.device).command_spec(ns.command_name)  # unknown names are refused before anything starts
    operator = _operator(ns)
    interactive = _terminal()
    # The prompt must be where the person reads: stdout only if it is a terminal (and not JSON).
    prompt_on = io.out if _is_tty(io.out) and not ns.json else io.err
    # What was typed at the prompt, and what it asked for: the hint of a refusal speaks to this person.
    typed: list[str] = []
    needed: list[str] = []

    async def read_answer() -> str | None:
        line = await io.read_line()
        if line is not None:
            typed.append(line)
        return line

    asking = terminal_approver(operator, read_line=read_answer, out=prompt_on)

    async def approve(request: ApprovalRequest) -> ApprovalDecision | None:
        needed.append(required_answer(request))
        return await asking(request)

    approver = approve if interactive else None
    ctx = _operator_ctx(operator, approver=approver, approver_trust="operator")
    io.watching = True
    await _start(lab, io)
    try:
        try:
            if ns.dry_run:
                check = await lab.preflight(ns.device, ns.command_name, params, ctx=ctx)
            else:
                job = await lab.submit(ns.device, ns.command_name, params, ctx=ctx)
        except LabmuxError as exc:
            if (
                exc.code == "invalid_parameters"
                and isinstance(exc.details, Mapping)
                and "schema" in exc.details
            ):
                # The core's hint points a model at details.schema, which a person here does not see.
                # Any other refusal keeps its own hint (a simulator's "declare the labware first").
                exc.hint = (
                    f"'labmux describe {ns.device}' lists the parameters of {ns.command_name} with their "
                    "units and ranges."
                )
            last = exc.details.get("last_error") if isinstance(exc.details, Mapping) else None
            if exc.code == "device_not_connected" and isinstance(last, Mapping):
                # Out of service since the start: "an operator must reconnect it" is this person, and
                # here that means fixing the cause and running the command again.
                fix = _one_line(last.get("hint") or "", 500)
                exc.hint = (
                    (f"{fix} " if fix else "")
                    + "Fix that (the device's transport in the lab configuration, its cable, its power) "
                    "and run the command again: each 'labmux call' connects the instruments anew."
                )
            raise
        if ns.dry_run:
            data = {"valid": True, "dry_run": True, **check.to_dict()}
            if ns.json:
                io.json(data)
            else:
                ask = (
                    "a person would be asked to approve it"
                    if check.needs_approval
                    else "it would run without asking"
                )
                io.say(f"valid: {ns.device}.{ns.command_name}, risk {data['risk']}; {ask}. Nothing was sent.")
                for reason in data.get("reasons", ()):
                    io.say(f"  {_one_line(reason, 300)}")
            return EXIT_OK
        finished, _ = await _until_stopped(io, job.wait())
        if not finished:
            if job.state in (JobState.PENDING_APPROVAL, JobState.QUEUED):
                # Ctrl-C before anything ran - at the approval prompt above all - refuses: the request
                # is withdrawn first, so that no line typed from here on can answer it.
                with contextlib.suppress(LabmuxError):  # it began to run this very moment
                    await lab.cancel(job.id, ctx=ctx)
                    await job.wait(_WITHDRAW_TIMEOUT_S)
                now = lab.jobs.get(job.id)  # the same job, read afresh
                if now.state is JobState.CANCELLED and now.started_at is None:
                    io.note(f"Interrupted: {job.id} was withdrawn before it ran. Nothing was sent.")
                    return EXIT_INTERRUPTED
            io.note(f"Stopped waiting: {job.id} is {job.state.value}.")
            await _leave(lab, io, operator=operator, command="call", ask=interactive)
            return EXIT_INTERRUPTED
        snapshot = job.snapshot()
        if ns.json:
            io.json(snapshot)
        else:
            error = snapshot.get("error")
            hint = _operator_hint(error, typed[-1] if typed else None, needed[-1] if needed else None)
            if hint and isinstance(error, Mapping):
                # The lab's hint is written for a model ("Ask the operator ..."); here the operator reads it.
                snapshot = {**snapshot, "error": {**error, "hint": hint}}
            _print_job(io, snapshot)
        return EXIT_OK if job.state.value == "succeeded" else EXIT_ERROR
    finally:
        await lab.close()


def _operator_hint(error: object, typed: str | None, needed: str | None) -> str | None:
    """A hint for the person at the terminal - who is the operator - for the refusals of an approval."""
    code = error.get("code") if isinstance(error, Mapping) else None
    if code == "approval_unavailable":
        return (
            "This command needs your approval, and 'labmux call' asks for it only when it runs at a terminal "
            "(stdin and stderr). Run it in a terminal, or add a standing approval for it to the lab's "
            "safety policy (safety.allow in the lab configuration)."
        )
    if code == "approval_timeout":
        return "Nobody answered in time, so nothing was sent. Run the command again and answer the question."
    if code != "approval_denied":
        return None
    answer = (typed or "").strip()
    if answer and needed and answer.lower() != needed.lower() and answer.lower().split()[0] != "no":
        return (
            f"You typed {_one_line(answer, 60)!r}; this request is approved only by typing "
            f"{_one_line(needed, 60)!r}. Run the command again to be asked again."
        )
    return "You refused it, so nothing was sent. Run the command again if you want it after all."


def _print_job(io: _Io, snapshot: Mapping[str, Any]) -> None:
    status = snapshot.get("status")
    io.say(f"{snapshot.get('job_id')} {status}")
    if snapshot.get("result") is not None:
        io.say(json.dumps(snapshot["result"], indent=2, ensure_ascii=False, default=str))
    error = snapshot.get("error")
    if isinstance(error, Mapping):
        message = _one_line(error.get("message", ""), 2000)
        loud = "DID NOT CONFIRM A SAFE STATE" in message
        # Ended by its stop (a stop command, the instrument's stop key): not a failure.
        label = "stopped: " if status == "cancelled" and error.get("code") == "stopped" else "error: "
        io.say(("WARNING: " if loud else label) + message)
        if error.get("hint"):
            io.say(f"hint: {_one_line(error['hint'], 2000)}")
        stop = (
            (error.get("details") or {}).get("device_stop")
            if isinstance(error.get("details"), Mapping)
            else None
        )
        if isinstance(stop, Mapping):
            confirmed = stop.get("outcome") == "stopped"
            # Accepted, not "at rest": parts that were moving may still be coming to rest.
            said = "accepted the stop" if confirmed else "DID NOT CONFIRM A SAFE STATE"
            text = f"device {stop.get('device_id')}: {said}"
            io.say(text if confirmed else f"WARNING: {text} ({_one_line(stop.get('error', ''), 500)})")
        if snapshot.get("started") is False:
            io.say("Nothing was sent to the instrument.")
        elif snapshot.get("started"):
            io.say("The command had started: the instrument may have acted in part. Read its state.")


async def _cmd_read(ns: argparse.Namespace, io: _Io) -> int:
    lab, _config, _path = _build(ns, io)
    device = lab.device(ns.device)
    for name in ns.properties:
        device.property_spec(name)
    await _start(lab, io)
    try:
        values = await lab.read(ns.device, ns.properties or None)
    finally:
        await lab.close()
    failed = any("error" in entry for entry in values.values())
    if ns.json:
        io.json({"device_id": device.id, "state": device.state.value, "properties": values})
    else:
        for name, entry in sorted(values.items()):
            io.say(f"{name} = {_value_text(entry)}")
    return EXIT_ERROR if failed else EXIT_OK


# -- commands: the emergency stop ------------------------------------------------------------------


def _console_request(
    url: str, token: str, operator: str, body: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """POST ``body`` as JSON to the running console as a program (bearer token), or GET without one.

    Never through a proxy, and in one piece, so that a refusal the console gives from the request's
    head alone reaches the operator on Windows too (:mod:`labmux._local_http`).
    """
    import urllib.error
    import urllib.request

    from labmux._local_http import local_opener

    headers = {"Authorization": f"Bearer {token}", "X-Labmux-Operator": operator}
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        url,
        data=None if body is None else json.dumps(body).encode("utf-8"),
        method="GET" if body is None else "POST",
        headers=headers,
    )
    try:
        with local_opener().open(request, timeout=_HTTP_TIMEOUT_S) as response:
            data = json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            error = json.loads(exc.read() or b"{}").get("error", {})
        except (ValueError, AttributeError):
            error = {}
        raise LabmuxError(
            f"the running lab refused: {_one_line(error.get('message') or exc.reason, 500)}",
            hint=_one_line(error.get("hint") or "See the console of the running lab.", 500),
        ) from None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise LabmuxError(
            f"the running lab's console did not answer at {url}: {exc}",
            hint="Is the process that operates the lab still running? 'labmux estop status' shows "
            "the state on disk.",
        ) from None
    return data if isinstance(data, dict) else {}


def _next_start_effects(config: LabConfig, path: Path, simulate: bool) -> list[str]:
    """For ``estop reset`` with no process running: the devices the next start connects, one line each.

    What each driver declares its connecting does (:func:`labmux.lab.connect_effects_line`).  A
    driver that cannot be loaded here does not hold the reset back; its line says that what its
    connecting does is not known.
    """
    from labmux.lab import connect_effects_line
    from labmux.registry import resolve_driver

    base = path.resolve().parent
    lines: list[str] = []
    for device_id, cfg in sorted(config.devices.items()):
        if not cfg.enabled:
            continue
        if cfg.simulate or simulate:
            lines.append(connect_effects_line(device_id, None))  # a simulation stands in for it
            continue
        try:
            effects = str(getattr(resolve_driver(cfg.driver, base_dir=base), "connect_effects", "") or "")
        except LabmuxError as exc:
            lines.append(
                f"{device_id} - what connecting does is not known: its driver could not be loaded here "
                f"({_one_line(exc.message, 200)})"
            )
            continue
        lines.append(connect_effects_line(device_id, effects.strip() or None))
    return lines


async def _held_back_by_console(console: Mapping[str, Any], operator: str) -> dict[str, str | None] | None:
    """What the running lab's reset would connect, from its console; ``None`` if unknown.

    ``{device id: its driver's connect_effects or None}`` (``Lab.held_back_effects``); empty when
    the running lab holds no device back.
    """
    try:
        status = await asyncio.to_thread(
            _console_request, f"{console['url']}/api/status", console["token"], operator
        )
    except LabmuxError:
        return None
    latch = status.get("emergency_stop")
    if not isinstance(latch, Mapping):
        return None
    held = latch.get("held_back")
    if not isinstance(held, Mapping):
        return {}
    return {
        _one_line(str(d), 100): (str(effects) if isinstance(effects, str) and effects else None)
        for d, effects in sorted(held.items())
    }


async def _engage_through_console(io: _Io, console: Mapping[str, Any], operator: str, reason: str) -> int:
    """``labmux estop engage`` through the console of the process that operates the lab."""
    try:
        summary = await asyncio.to_thread(
            _console_request, f"{console['url']}/api/estop", console["token"], operator, {"reason": reason}
        )
    except LabmuxError as exc:
        raise LabmuxError(
            f"THE EMERGENCY STOP WAS NOT ENGAGED: {exc.message}",
            hint=f"{exc.hint} {_STOP_BY_HAND}".strip(),
        ) from None
    io.say("The emergency stop is engaged; the running lab stopped its devices:")
    _print_stop_summary(io, summary)
    return EXIT_OK if "warning" not in summary else EXIT_ERROR


async def _engage_without_configuration(ns: argparse.Namespace, io: _Io, problem: LabmuxError) -> int:
    """``labmux estop engage`` when the lab configuration cannot be read (a file being edited, say).

    A stop must not depend on that file.  Where the process that operates the lab keeps its state
    in the default state directory beside the file, the stop goes to that process's console.
    Anywhere else this command cannot tell which lab to stop, or where its latch lives, so it says
    in capitals that nothing was engaged and how to stop the lab instead.
    """
    not_engaged = LabmuxError(
        f"THE EMERGENCY STOP WAS NOT ENGAGED: the lab configuration could not be read: {problem.message}",
        hint=f"{problem.hint or ''} Stop the lab where it runs - the console's EMERGENCY STOP button, ! in "
        f"'labmux chat', the emergency_stop tool of its MCP client - and fix the file afterwards. "
        f"{_STOP_BY_HAND}".strip(),
    )
    try:
        path = _config_path(ns)
    except LabmuxError:
        raise not_engaged from None
    state = path.resolve().parent / ".labmux"
    if ns.simulate:
        state = state / "simulated"
    try:
        console = _running_console(state)
    except ConfigurationError:
        console = None
    if console is None:
        raise not_engaged from None
    io.note(
        f"warning: {path} could not be read ({_one_line(problem.message, 300)}); the stop goes to the "
        f"labmux process that keeps its state in {state}, beside it."
    )
    operator = _operator(ns)
    reason = " ".join(ns.reason)[:_MAX_REASON_CHARS] or f"engaged with 'labmux estop' by {operator}"
    return await _engage_through_console(io, console, operator, reason)


async def _cmd_estop(ns: argparse.Namespace, io: _Io) -> int:
    from labmux.lab import connect_effects_line

    try:
        config, path = _load(ns)
    except LabmuxError as exc:
        if ns.action != "engage":
            raise
        return await _engage_without_configuration(ns, io, exc)
    simulate = bool(ns.simulate)
    state = _state_dir(config, path, simulate)
    operator = _operator(ns)
    held: bool | None
    try:
        console = _running_console(state)
        held = console is not None or _lock_holder(state)
    except ConfigurationError as exc:
        # The state directory cannot be used: nobody can tell from here who operates the lab.
        if ns.action == "status":
            return _estop_status(io, ns, config, path, simulate, None, None, unknown=exc.message)
        raise ConfigurationError(
            ("THE EMERGENCY STOP WAS NOT ENGAGED - " if ns.action == "engage" else "")
            + f"nothing was changed: {exc.message}",
            hint=f"{exc.hint} {_STOP_BY_HAND}".strip(),
            details=exc.details,
        ) from None
    if ns.action == "status":
        return _estop_status(io, ns, config, path, simulate, console, held)
    if ns.action == "engage":
        reason = " ".join(ns.reason)[:_MAX_REASON_CHARS] or f"engaged with 'labmux estop' by {operator}"
        if console is not None:
            return await _engage_through_console(io, console, operator, reason)
        if held:
            raise ConfigurationError(
                "THE EMERGENCY STOP WAS NOT ENGAGED: the lab is operated by a labmux process without a "
                "console, which this command cannot reach",
                hint="Stop it where it runs: in 'labmux chat' type ! in the chat; for 'labmux mcp' have its "
                "MCP client call the emergency_stop tool. Without a way to reach it, use the instruments' "
                "own stop or power switches.",
            )
        bare = _bare_lab(config, path, simulate)
        await bare.start()
        try:
            await bare.emergency_stop(reason, ctx=_operator_ctx(operator))
        finally:
            await bare.close()
        io.say(
            "The emergency stop is engaged and saved: no labmux process operates this lab, so no device "
            "was told anything, and the next start of the lab comes up stopped."
        )
        return EXIT_OK
    # reset
    note = (ns.note or "").strip()
    if not note:
        raise UsageError(
            "'labmux estop reset' needs --note TEXT: what was wrong, and why it is safe to continue"
        )
    if not _terminal():
        raise ConfigurationError(
            "resetting the emergency stop needs a person at a terminal",
            hint="Run 'labmux estop reset --note ...' in a terminal, or reset it in the operator console.",
        )
    if console is not None:
        io.note(f"The lab is operated by the process at {console['url']}/; the reset goes through it.")
    elif held:
        raise ConfigurationError(
            "the lab is operated by a labmux process without a console, which this command cannot reach",
            hint="Reset it in that process (/reset in 'labmux chat'), or stop that process first and run "
            "this again ('labmux mcp' has no reset of its own; started with --console, its console has one).",
        )
    lab: Lab | None = None
    if console is None:
        lab = _bare_lab(config, path, simulate)  # the latch as the next start would find it
        if not lab.estop.engaged:
            lab.audit.close()
            io.say("The emergency stop is not engaged; there is nothing to reset.")
            return EXIT_OK
        io.note(
            f"Engaged by {_requester_text(lab.estop.engaged_by or '?')}: {_requester_text(lab.estop.reason, 500)}"
        )
    # Before the person confirms: device by device, what its driver declares connecting does.
    lines: list[str] | None
    if console is not None:
        held_back = await _held_back_by_console(console, operator)
        lines = None if held_back is None else [connect_effects_line(d, e) for d, e in held_back.items()]
    else:
        lines = _next_start_effects(config, path, simulate)  # no process runs: the next start connects
    if lines != []:  # the running lab holds none back: there is nothing to connect
        io.note(
            "Resetting connects the instruments that were not connected while the stop was engaged "
            + ("(at the next start of the lab) " if console is None else "")
            + "- connecting initialises an instrument, and for some that makes it move"
            + (":" if lines else ".")
        )
        for line in lines or []:
            io.note(f"  {line}")
    answer = await io.ask(f"Reset the emergency stop as {operator}? Type 'reset' to confirm: ")
    if (answer or "").strip() != "reset":
        if lab is not None:
            lab.audit.close()
        io.note("Not reset: the emergency stop stays as it is.")
        return EXIT_ERROR
    connected: Mapping[str, Any] = {}
    if console is not None:
        data = await asyncio.to_thread(
            _console_request,
            f"{console['url']}/api/estop/reset",
            console["token"],
            operator,
            {"note": note, "acknowledged": True},
        )
        engaged = bool((data.get("emergency_stop") or {}).get("engaged"))
        if not engaged and data.get("reset") is False:
            io.say("The emergency stop was not engaged; there was nothing to reset.")
            return EXIT_OK
        devices = data.get("devices")
        connected = devices if isinstance(devices, Mapping) else {}
    else:
        assert lab is not None
        try:
            await lab.reset_emergency_stop(operator=operator, note=note)
        except (AuditError, LabmuxError) as exc:
            raise LabmuxError(
                f"the emergency stop is STILL ENGAGED: {exc.message}", hint=exc.hint, details=exc.details
            ) from exc
        finally:
            lab.audit.close()
        engaged = lab.estop.engaged
    if engaged:
        io.say("The emergency stop is STILL ENGAGED.")
        return EXIT_ERROR
    io.say(f"The emergency stop is released, recorded in the audit log as reset by {operator}.")
    # The running lab connected the instruments it had held back while the stop was engaged; the
    # reset stands also for one that could not be connected (it is out of service, and said so).
    ready = sorted(str(d) for d, error in connected.items() if not error)
    if ready:
        io.say(f"connected: {', '.join(ready)}")
    for device_id, error in sorted(connected.items()):
        if error:
            message = error.get("message", error) if isinstance(error, Mapping) else error
            io.say(
                f"could not be connected: {_one_line(device_id)}: {_one_line(message, 500)} "
                "- fix it, then restart labmux, which connects it (no front end reconnects a single device)."
            )
    return EXIT_OK


def _estop_status(
    io: _Io,
    ns: argparse.Namespace,
    config: LabConfig,
    path: Path,
    simulate: bool,
    console: Mapping[str, Any] | None,
    held: bool | None,
    *,
    unknown: str = "",
) -> int:
    from labmux.safety.estop import EmergencyStop

    state = _state_dir(config, path, simulate)
    warnings: list[str] = []
    try:
        lab = _bare_lab(config, path, simulate)  # reads the latch and checks it against the audit log
        latch = lab.estop.to_dict()
        warnings = [w for w in lab.warnings if "latch" in w or "emergency-stop" in w or "emergency stop" in w]
        lab.audit.close()
    except LabmuxError as exc:
        latch = EmergencyStop(state / "estop.json").to_dict()
        warnings = [f"the audit log could not be consulted: {exc.message}"]
    running: dict[str, Any] = {"operated": held, "console": console["url"] + "/" if console else None}
    if held is None:
        running["problem"] = unknown
    if ns.json:
        io.json({"emergency_stop": latch, "warnings": warnings, "process": running, "state_dir": str(state)})
        return EXIT_OK
    if latch.get("engaged"):
        when = latch.get("engaged_at")
        stamp = (
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(when))
            if isinstance(when, (int, float))
            else "?"
        )
        io.say(
            f"ENGAGED since {stamp} by {_requester_text(latch.get('engaged_by') or '?')}: "
            f"{_requester_text(latch.get('reason') or '', 500)}"
        )
    else:
        io.say("released")
    for warning in warnings:
        io.say(f"warning: {_one_line(warning, 2000)}")
    if console is not None:
        io.say(f"The lab is operated by a running labmux process; its console: {console['url']}/")
    elif held is None:
        io.say(
            f"Whether a labmux process operates this lab could not be found out: {_one_line(unknown, 600)}"
        )
    elif held:
        io.say("The lab is operated by a running labmux process (without a console).")
    else:
        io.say("No labmux process operates this lab right now.")
    return EXIT_OK


# -- commands: the audit log -----------------------------------------------------------------------


def _audit_target(ns: argparse.Namespace) -> tuple[Path, Path | None, Path]:
    """The audit log, its anchor file if there is one, and where the anchors were looked for."""
    if getattr(ns, "file", None):
        audit = Path(ns.file).expanduser()
        anchors = audit.with_name(audit.stem + ".anchors.jsonl")
    else:
        config, path = _load(ns)
        audit, anchors = _audit_paths(config, path, bool(ns.simulate))
    if getattr(ns, "anchors", None):
        anchors = Path(ns.anchors).expanduser()
        if not anchors.is_file():  # named on purpose: verifying without it would say less than asked
            raise ConfigurationError(
                f"there is no anchor file at {anchors}", hint="Check the path given with --anchors."
            )
    return audit, anchors if anchors.is_file() else None, anchors


async def _cmd_audit(ns: argparse.Namespace, io: _Io) -> int:
    from labmux.audit import verify_audit_file

    audit, anchors, looked = _audit_target(ns)
    if not audit.is_file():
        raise ConfigurationError(
            f"there is no audit log at {audit}",
            hint="A lab writes it when it first starts; check -c / --file.",
        )
    if ns.action == "verify":
        try:
            result = verify_audit_file(audit, anchors=anchors)
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigurationError(f"cannot read {audit}: {exc}") from exc
        # Whoever can cut the log can delete its anchors: without them a log with records is not
        # verified. The lab's own log fails; a copy named with --file passes with a warning.
        unanchored = (
            f"the chain of the {result.records} record(s) present is consistent, but the anchor file is "
            f"missing (none at {looked}), so records removed from the end of the log would not be noticed"
            if result.ok and anchors is None and result.records
            else None
        )
        own_log = not getattr(ns, "file", None)
        ok = result.ok and not (unanchored and own_log)
        if ns.json:
            io.json(
                {
                    "ok": ok,
                    "file": str(audit),
                    "records": result.records,
                    "anchors": result.anchors,
                    "problem": result.problem or (unanchored if own_log else None),
                    "line": result.line,
                    "head": result.head,
                    **({"warning": unanchored} if unanchored and not own_log else {}),
                }
            )
            return EXIT_OK if ok else EXIT_ERROR
        if unanchored and own_log:
            io.say(f"{audit}: NOT VERIFIED: {unanchored}.")
            io.say(
                "If the anchor file was deleted, find out why; the lab writes a new one, which can vouch "
                "only for records from then on."
            )
            return EXIT_ERROR
        if unanchored:
            io.note(f"warning: {unanchored}.")
        if result.ok:
            checked = (
                f", checked against {result.anchors} anchor(s) in {anchors}"
                if anchors
                else f", no anchor file (none at {looked}; name it with --anchors)"
            )
            io.say(f"{audit}: intact - {result.records} record(s){checked}.")
            return EXIT_OK
        where = f" at line {result.line}" if result.line is not None else ""
        io.say(f"{audit}: BROKEN{where}: {result.problem}")
        io.say(
            f"The first {result.records} record(s) are intact. Keep the file as it is and find out what happened."
        )
        return EXIT_ERROR
    return await _audit_tail(ns, io, audit)


def _record_line(record: Mapping[str, Any]) -> str:
    fields = {k: v for k, v in record.items() if k not in ("seq", "ts", "event", "hash", "prev")}
    text = json.dumps(fields, ensure_ascii=False, separators=(",", ":"), default=str, sort_keys=True)
    return f"{record.get('seq', '?'):>6} {record.get('ts', '')} {record.get('event', '?')} {_one_line(text, 400)}"


def _read_records(audit: Path, start: int = 0) -> tuple[list[dict[str, Any]], int]:
    """Complete records from byte ``start`` on, and the offset after the last complete line."""
    with audit.open("rb") as handle:
        handle.seek(start)
        data = handle.read()
    end = data.rfind(b"\n") + 1
    records = []
    for raw in data[:end].splitlines():
        if not raw.strip():
            continue
        try:
            record = json.loads(raw)
        except ValueError:
            record = {"event": "(unreadable line)"}
        if isinstance(record, dict):
            records.append(record)
    return records, start + end


async def _audit_tail(ns: argparse.Namespace, io: _Io, audit: Path) -> int:
    records, offset = _read_records(audit)

    def show(items: Sequence[Mapping[str, Any]]) -> None:
        for record in items:
            if ns.json:
                io.say(json.dumps(record, ensure_ascii=False, sort_keys=True, default=str))
            else:
                io.say(_record_line(record))

    show(records[-ns.n :] if ns.n > 0 else [])
    if not ns.follow:
        return EXIT_OK
    io.watching = True
    while not io.stop.is_set():
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(0.5):
                await io.stop.wait()
        size = _file_size(audit)
        if size is None:
            continue
        if size < offset:  # replaced or cut: start again from its beginning
            offset = 0
        if size > offset:
            records, offset = _read_records(audit, offset)
            show(records)
    return EXIT_OK


# -- commands: scaffolds ---------------------------------------------------------------------------


async def _cmd_new_driver(ns: argparse.Namespace, io: _Io) -> int:
    from labmux.scaffold import new_driver

    made = new_driver(ns.name, ns.capability, out=ns.out, yaml=ns.yaml, force=ns.force)
    io.say(f"Wrote {len(made.files)} file(s):")
    for file in made.files:
        io.say(f"  {file}")
    io.say("")
    io.say("Next:")
    for step in made.next_steps:
        io.say(f"  {step}")
    return EXIT_OK


async def _cmd_new_capability(ns: argparse.Namespace, io: _Io) -> int:
    from labmux.scaffold import new_capability

    made = new_capability(ns.name, out=ns.out, force=ns.force)
    io.say(f"Wrote {len(made.files)} file(s):")
    for file in made.files:
        io.say(f"  {file}")
    io.say("")
    io.say("Next:")
    for step in made.next_steps:
        io.say(f"  {step}")
    return EXIT_OK


# -- the parser ------------------------------------------------------------------------------------

_Handler = Callable[[argparse.Namespace, _Io], Awaitable[int]]


class _Formatter(argparse.RawDescriptionHelpFormatter):
    pass


def _common(parser: argparse.ArgumentParser, *, config: bool = True, simulate: bool = True) -> None:
    if config:
        parser.add_argument(
            "-c",
            "--config",
            metavar="PATH",
            help="the lab configuration (default: $LABMUX_CONFIG, else ./lab.yaml)",
        )
    if simulate:
        parser.add_argument(
            "--simulate",
            action="store_true",
            help="replace every device by its simulation (state is kept apart, in <state_dir>/simulated)",
        )
    parser.add_argument("--debug", action="store_true", default=argparse.SUPPRESS, help="show tracebacks")


def _add(
    sub: Any, name: str, summary: str, example: str, handler: _Handler, details: str = ""
) -> argparse.ArgumentParser:
    parser: argparse.ArgumentParser = sub.add_parser(
        name,
        help=summary,
        description=summary + (f"\n\n{details}" if details else ""),
        epilog=f"example:\n  {example}",
        formatter_class=_Formatter,
    )
    parser.set_defaults(handler=handler, command=name)
    return parser


def build_parser() -> argparse.ArgumentParser:
    """The argument parser of ``labmux`` (every subcommand with its own ``--help``)."""
    parser = argparse.ArgumentParser(
        prog="labmux",
        description="labmux - laboratory instruments behind one safety-first interface, for people and AI models.",
        epilog="Start here:  labmux init && labmux check && labmux chat\n"
        "Every command has its own --help with an example.",
        formatter_class=_Formatter,
    )
    parser.add_argument("--version", action="version", version=f"labmux {__version__}")
    parser.add_argument("--debug", action="store_true", default=False, help="show tracebacks of errors")
    sub = parser.add_subparsers(title="commands", metavar="COMMAND")

    p = _add(
        sub,
        "init",
        "write a starter lab.yaml (a bench of simulated instruments)",
        "labmux init my-lab",
        _cmd_init,
        "Nothing in it touches real hardware. Existing files are never overwritten without --force.",
    )
    p.add_argument(
        "dir", nargs="?", default=".", metavar="DIR", help="where to write lab.yaml (default: here)"
    )
    p.add_argument("--force", action="store_true", help="overwrite an existing lab.yaml")
    _common(p, config=False, simulate=False)

    p = _add(
        sub,
        "check",
        "validate a lab configuration, or check drivers without hardware",
        "labmux check --driver ./drivers/os20_stirrer.yaml",
        _cmd_check,
        "Without --driver: validate the configuration (every problem at once), resolve every driver and\n"
        "run its conformance checks on its simulation, and the checks of declarative driver files.\n"
        "With --driver: check driver classes or files on their own (what a driver author runs).\n"
        "With --connect: also connect the devices for real, identify them and read their properties\n"
        "once. No command is sent, but connecting runs each driver's connect sequence, which for some\n"
        "instruments acts (the confirmation shows what the drivers declare); real instruments need\n"
        "--yes or a confirmation.",
    )
    p.add_argument(
        "--driver",
        action="append",
        metavar="NAME|FILE",
        help="a registered driver name, module:Class, path/to/driver.py[:Class] or a .yaml driver file "
        "(repeatable)",
    )
    p.add_argument(
        "--option",
        action="append",
        metavar="KEY=VALUE",
        help="a driver option for --driver (repeatable; values are read as YAML scalars)",
    )
    p.add_argument(
        "--connect", action="store_true", help="also connect the devices for real and read them once"
    )
    p.add_argument("--yes", action="store_true", help="confirm --connect for real instruments without asking")
    p.add_argument("--json", action="store_true", help="print the report as JSON")
    _common(p)

    p = _add(
        sub,
        "chat",
        "talk to the lab: a model operates it, you approve and can stop everything",
        'labmux chat -p "What is on the bench?"',
        _cmd_chat,
        "Type ! and Enter at any time for the emergency stop. The model comes from --backend/--model,\n"
        "else the configuration's agent section, else Anthropic's Claude (which needs credentials:\n"
        "'ant auth login' or ANTHROPIC_API_KEY; the 'scripted' backend needs none).",
    )
    p.add_argument("-p", "--prompt", help="one-shot: run this one request, print the outcome and exit")
    p.add_argument("--backend", help="model backend (a name from 'labmux plugins --group backends')")
    p.add_argument("--model", help="the model to ask for")
    p.add_argument("--operator", help="your name, recorded as the approver (default: your user name)")
    p.add_argument(
        "--console",
        nargs="?",
        type=int,
        const=8765,
        metavar="PORT",
        help="also host the operator console on 127.0.0.1:PORT (default 8765)",
    )
    p.add_argument(
        "--public-url",
        metavar="URL",
        help="the address people open when a proxy forwards the console, e.g. "
        "https://NAME-8765.app.github.dev (default: server.public_url)",
    )
    p.add_argument(
        "--show-thinking", action="store_true", help="show the model's reasoning where it is given"
    )
    _common(p)

    p = _add(
        sub,
        "serve",
        "the operator console in a browser (with --mcp also the MCP endpoint)",
        "labmux serve --mcp --open",
        _cmd_serve,
        "The sign-in link and everything else go to stderr. Ctrl-C stops serving; jobs that are\n"
        "still active are listed, and you are asked whether to stop all devices.",
    )
    p.add_argument("--host", help="address to listen on (default: server.host, else 127.0.0.1)")
    p.add_argument("--port", type=int, help="port (default: server.port, else 8765; 0 for any free one)")
    p.add_argument(
        "--mcp", action="store_true", help="also serve the MCP endpoint at /mcp (with its own token)"
    )
    p.add_argument("--no-chat", action="store_true", help="no browser chat (no model is started)")
    p.add_argument("--backend", help="model backend of the browser chat")
    p.add_argument("--model", help="the model the browser chat asks for")
    p.add_argument(
        "--operator", help="your name, for what this command does itself (default: your user name)"
    )
    p.add_argument("--open", action="store_true", help="open the console in a browser")
    p.add_argument(
        "--allow-remote",
        action="store_true",
        help="allow a --host other than this computer (labmux has no TLS: read the warning it prints)",
    )
    p.add_argument(
        "--allowed-host", action="append", metavar="NAME", help="another name the console is reached under"
    )
    p.add_argument("--rotate-client-token", action="store_true", help="replace the MCP client token")
    p.add_argument(
        "--public-url",
        metavar="URL",
        help="the address people open when a proxy forwards the console, e.g. "
        "https://NAME-8765.app.github.dev (default: server.public_url)",
    )
    _common(p)

    p = _add(
        sub,
        "mcp",
        "serve the lab to one MCP client on stdin/stdout",
        "labmux mcp -c /path/to/lab.yaml --console",
        _cmd_mcp,
        "stdout carries the protocol and nothing else; messages go to stderr. With --console the same\n"
        "process hosts the operator console (approvals above what an MCP client may confirm, stop, reset).",
    )
    p.add_argument(
        "--console",
        nargs="?",
        type=int,
        const=8765,
        metavar="PORT",
        help="also host the operator console on 127.0.0.1:PORT (default 8765)",
    )
    p.add_argument(
        "--public-url",
        metavar="URL",
        help="the address people open when a proxy forwards the console, e.g. "
        "https://NAME-8765.app.github.dev (default: server.public_url)",
    )
    p.add_argument("--actor", default="mcp", help="prefix of the actor recorded for requests (default: mcp)")
    p.add_argument("--operator", help=argparse.SUPPRESS)
    _common(p)

    p = _add(
        sub,
        "console",
        "open the operator console of the running lab",
        "labmux console --print",
        _cmd_console,
        "Reads <state_dir>/console.json, which the process that operates the lab writes.",
    )
    p.add_argument("--print", action="store_true", help="print the sign-in link instead of opening a browser")
    _common(p)

    p = _add(
        sub,
        "devices",
        "list the configured devices (without connecting)",
        "labmux devices --json",
        _cmd_devices,
    )
    p.add_argument("--json", action="store_true", help="print JSON")
    _common(p)

    p = _add(
        sub,
        "describe",
        "the full interface of one device (without connecting)",
        "labmux describe heater_shaker",
        _cmd_describe,
    )
    p.add_argument("device", metavar="DEVICE")
    p.add_argument("--json", action="store_true", help="print JSON")
    _common(p)

    p = _add(
        sub,
        "call",
        "run one command through the full safety pipeline, as the operator",
        "labmux call heater_shaker set_temperature temperature_c=37",
        _cmd_call,
        "Values are read as JSON where they parse, else as text. Approvals are asked on this terminal.",
    )
    p.add_argument("device", metavar="DEVICE")
    p.add_argument("command_name", metavar="COMMAND")
    p.add_argument("params", nargs="*", metavar="name=value")
    p.add_argument("--dry-run", action="store_true", help="check the request completely; send nothing")
    p.add_argument("--operator", help="your name (default: your user name)")
    p.add_argument("--json", action="store_true", help="print the job as JSON")
    _common(p)

    p = _add(sub, "read", "read properties of one device", "labmux read balance weight_g", _cmd_read)
    p.add_argument("device", metavar="DEVICE")
    p.add_argument("properties", nargs="*", metavar="PROPERTY", help="default: all")
    p.add_argument("--json", action="store_true", help="print JSON")
    _common(p)

    p = _add(
        sub,
        "plugins",
        "what the registry holds, and where each plugin comes from",
        "labmux plugins --group drivers",
        _cmd_plugins,
    )
    p.add_argument(
        "--group", help="one group: capabilities, drivers, transports, simulators, safety_rules, backends"
    )
    p.add_argument("--json", action="store_true", help="print JSON")
    _common(p, config=False, simulate=False)

    p = _add(
        sub,
        "spec",
        "export the standard (capabilities, tools, schemas) as JSON",
        "labmux spec --out spec/",
        _cmd_spec,
        "With CAPABILITY: what a driver must and may implement for it.",
    )
    p.add_argument("capability", nargs="?", metavar="CAPABILITY", help="outline one capability")
    p.add_argument("--out", metavar="DIR", help="write one file per document into DIR")
    p.add_argument("--json", action="store_true", help="print the documents as one JSON object")
    _common(p, config=False, simulate=False)

    p = _add(
        sub,
        "audit",
        "verify or show the audit log",
        "labmux audit verify",
        _cmd_audit,
        "verify: check the hash chain and the anchors; exit 1 when broken, saying where.\n"
        "tail: the newest records (-n), and with --follow the ones that come.",
    )
    p.add_argument("action", choices=["verify", "tail"])
    p.add_argument("--file", metavar="PATH", help="an audit log file instead of the configuration's")
    p.add_argument(
        "--anchors",
        metavar="PATH",
        help="verify: its anchor file (default: the configuration's, or <file>.anchors.jsonl beside --file)",
    )
    p.add_argument("-n", type=int, default=20, help="tail: how many records (default 20)")
    p.add_argument("--follow", action="store_true", help="tail: keep printing new records until Ctrl-C")
    p.add_argument("--json", action="store_true", help="print JSON (tail: one record per line)")
    _common(p)

    p = _add(
        sub,
        "estop",
        "the emergency stop: status, engage, reset",
        "labmux estop reset --note 'jammed plate removed, deck checked'",
        _cmd_estop,
        "engage and reset go through the running lab's console when a process operates the lab;\n"
        "otherwise they change the latch file (the next start comes up stopped) and the audit log.\n"
        "reset asks for the word 'reset' at a terminal and never works without one.",
    )
    p.add_argument("action", choices=["status", "engage", "reset"])
    p.add_argument("reason", nargs="*", metavar="REASON", help="engage: why")
    p.add_argument("--note", help="reset: what was wrong, and why it is safe to continue")
    p.add_argument("--operator", help="your name (default: your user name)")
    p.add_argument("--json", action="store_true", help="status: print JSON")
    _common(p)

    p = _add(
        sub,
        "new-driver",
        "write the starting point of a driver (a Python package, or --yaml a driver file)",
        "labmux new-driver acme.thermo_bath --capability temperature_control --capability stirring",
        _cmd_new_driver,
    )
    p.add_argument("name", metavar="NAME", help="the driver's registry name, e.g. acme.thermo_bath")
    p.add_argument(
        "--capability", action="append", required=True, metavar="ID", help="a capability (repeatable)"
    )
    p.add_argument("--yaml", action="store_true", help="a declarative driver file instead of Python")
    p.add_argument("--out", default=".", metavar="DIR", help="where to write (default: here)")
    p.add_argument("--force", action="store_true", help="overwrite existing files")
    _common(p, config=False, simulate=False)

    p = _add(
        sub,
        "new-capability",
        "write a capability module and its lint test",
        "labmux new-capability plasma_etching --out src/mylab/",
        _cmd_new_capability,
    )
    p.add_argument("name", metavar="NAME", help="the capability id, e.g. plasma_etching")
    p.add_argument("--out", default=".", metavar="DIR", help="where to write (default: here)")
    p.add_argument("--force", action="store_true", help="overwrite existing files")
    _common(p, config=False, simulate=False)
    return parser


# -- running ---------------------------------------------------------------------------------------


async def amain(
    argv: Sequence[str] | None = None,
    *,
    stop: asyncio.Event | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    signals: bool = False,
) -> int:
    """Run one ``labmux`` command in the running event loop and return its exit status.

    :param stop: set it to end a command that serves (``serve``, ``mcp``,
        ``audit tail --follow``) the way Ctrl-C does.
    :param signals: handle SIGINT and SIGTERM in this loop (what :func:`main` does).
    """
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    parser = build_parser()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            ns = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else EXIT_USAGE
    handler: _Handler | None = getattr(ns, "handler", None)
    if handler is None:
        parser.print_help(err)
        return EXIT_USAGE
    io = _Io(out, err, stop or asyncio.Event())
    debug = bool(getattr(ns, "debug", False))
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    interrupted = False
    installed: list[signal.Signals] = []

    def on_signal() -> None:
        # A command that serves winds down on the first press (and may ask a question on the
        # way out); a second press, or a press during any other command, interrupts it.
        nonlocal interrupted
        if io.watching and not io.stop.is_set():
            io.stop.set()
        elif task is not None and not interrupted:
            interrupted = True
            task.cancel()

    if signals:
        # The chat handles Ctrl-C itself (it interrupts a turn, not the program).
        wanted = [signal.SIGTERM] if ns.command == "chat" else [signal.SIGINT, signal.SIGTERM]
        for signum in wanted:
            with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                loop.add_signal_handler(signum, on_signal)
                installed.append(signum)
    try:
        return await _run(handler, ns, io, debug)
    except asyncio.CancelledError:
        if not interrupted:
            raise
        if task is not None:
            task.uncancel()
        io.note("interrupted")
        return EXIT_INTERRUPTED
    finally:
        for signum in installed:
            with contextlib.suppress(Exception):
                loop.remove_signal_handler(signum)
        await io.close()


async def _run(handler: _Handler, ns: argparse.Namespace, io: _Io, debug: bool) -> int:
    try:
        return await handler(ns, io)
    except UsageError as exc:
        io.note(f"error: {_printable(exc)}")
        io.note(f"hint: see 'labmux {ns.command} --help'")
        return EXIT_USAGE
    except LabmuxError as exc:
        _print_error(io, exc, debug)
        return EXIT_ERROR
    except KeyboardInterrupt:
        io.note("interrupted")
        return EXIT_INTERRUPTED
    except Exception as exc:
        if debug:
            io.note(_printable("".join(traceback.format_exception(exc)).rstrip()))
        io.note(f"error: unexpected {type(exc).__name__}: {_one_line(exc, 1000)}")
        io.note(
            "hint: This is a bug in labmux or in a plugin. Run again with --debug and report the traceback."
        )
        return EXIT_ERROR


def main(argv: Sequence[str] | None = None) -> int:
    """The ``labmux`` console script: run one command and return its exit status."""
    try:
        return asyncio.run(amain(argv, signals=True))
    except KeyboardInterrupt:
        sys.stderr.write("interrupted\n")
        return EXIT_INTERRUPTED
