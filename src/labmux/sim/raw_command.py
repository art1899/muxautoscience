"""Simulated raw passthrough: a minimal SCPI instrument on the other end of the line.

It answers the IEEE 488.2 common queries and keeps a SCPI error queue, which
is enough to rehearse commissioning dialogues ("*IDN?", "SYST:ERR?") and to
show what an escape hatch looks like from the model's side: the reply is
whatever the instrument says, and a message that gets no reply times out.

Helpers are named ``_sim_raw_...``: mixins end up in one class with the
mixins of other capabilities, where a shorter name (``_answer``) would
silently replace, or be replaced by, another mixin's helper of the same name.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from labmux.capabilities.raw_command import RawCommand, RawResponse
from labmux.errors import CommandTimeoutError, ConfigurationError
from labmux.sim.base import SimClock

__all__ = ["SimRawCommand"]

_NO_ERROR = '0,"No error"'
_UNDEFINED_HEADER = '-113,"Undefined header"'
#: Time the simulated instrument takes to answer a query.
_REPLY_DELAY_S = 0.01

#: Queries that always get the same answer.
_FIXED_REPLIES = {
    "*IDN?": "labmux,Simulated Instrument,SIM-0001,1.0",
    "*OPC?": "1",
    "*TST?": "0",
    "*ESR?": "0",
    "*ESE?": "0",
    "*SRE?": "0",
    "SYST:VERS?": "1999.0",
    "SYSTEM:VERSION?": "1999.0",
}
_ERROR_QUERIES = frozenset({"SYST:ERR?", "SYST:ERR:NEXT?", "SYSTEM:ERROR?", "SYSTEM:ERROR:NEXT?"})
#: Common commands that are accepted without a reply and, on this instrument, without an effect.
_SILENT_COMMANDS = frozenset({"*RST", "*WAI", "*OPC", "*ESE", "*SRE"})


class SimRawCommand(RawCommand):
    """Simulated SCPI line: the IEEE 488.2 common commands and an error queue, nothing else.

    It answers ``*IDN?``, ``*OPC?``, ``*TST?``, ``*STB?`` (4 while the error
    queue holds something, else 0), ``*ESR?``, ``*ESE?``, ``*SRE?``,
    ``SYST:VERS?`` and ``SYST:ERR?``, and accepts ``*RST``, ``*CLS``, ``*WAI``,
    ``*OPC``, ``*ESE`` and ``*SRE`` without a reply.  As on a real SCPI
    instrument, a message it does not know is accepted without a reply and
    leaves ``-113,"Undefined header"`` in the error queue, which ``SYST:ERR?``
    reads out one entry at a time and ``*CLS`` empties.  A reply takes 10 ms;
    waiting for one that does not come, or not for long enough, lasts
    ``timeout_s`` and then fails with a timeout error, as it would on the
    wire - the message has been sent all the same.  Further canned replies can
    be given in ``raw_replies``.  Every message sent is recorded in
    ``sim_raw_log``.  There is nothing to stop: the stop of this mixin does
    nothing.

    Simulation state:

    * ``sim_raw_log`` - every message sent, in order.
    * ``sim_raw_errors`` - the instrument's error queue (SCPI error strings), oldest first.
    * ``sim_raw_replies`` - ``{message: reply}`` the instrument knows, besides the built-in
      ones; messages are looked up as sent, without the white space around them.

    Options: ``raw_replies`` (``{}``): extra ``{message: reply}``, matched exactly
    (apart from white space around the message); a reply of None makes the
    message a known command without a reply.  Anything but a mapping is a
    ``ConfigurationError`` when the device is created.
    """

    # Provided by SimDevice.
    clock: SimClock
    options: Any
    noise: Callable[[float], float]

    def sim_init(self) -> None:
        self.sim_raw_log: list[str] = []
        self.sim_raw_errors: list[str] = []
        replies: Any = getattr(self.options, "raw_replies", None)
        if replies is not None and not isinstance(replies, Mapping):
            raise ConfigurationError(
                f"raw_replies must map messages to replies, not be {replies!r}",
                hint="Give it as {message: reply}; a reply of null makes the message a command without a reply.",
            )
        # Messages are compared without the white space around them (a terminator, say), so the
        # phrase book is kept that way: "MEAS:VOLT?\n" in the options answers "MEAS:VOLT?".
        self.sim_raw_replies: dict[str, str | None] = {
            str(message).strip(): None if reply is None else str(reply)
            for message, reply in (replies or {}).items()
        }

    async def sim_stop(self) -> None:
        """Nothing to do: a raw message is over once it has been answered."""

    def _sim_raw_answer(self, message: str) -> str | None:
        """What the instrument does with one message, and the reply it sends (None: no reply)."""
        text = message.strip()
        if text in self.sim_raw_replies:
            return self.sim_raw_replies[text]
        # The header is what comes before the arguments: "*ESE 32" is the command *ESE.
        header = text.split(None, 1)[0].upper() if text else ""
        if header in _FIXED_REPLIES:
            return _FIXED_REPLIES[header]
        if header == "*STB?":
            return "4" if self.sim_raw_errors else "0"  # bit 2: the error queue is not empty
        if header in _ERROR_QUERIES:
            return self.sim_raw_errors.pop(0) if self.sim_raw_errors else _NO_ERROR
        if header == "*CLS":
            self.sim_raw_errors.clear()
            return None
        if header in _SILENT_COMMANDS:
            return None
        self.sim_raw_errors.append(_UNDEFINED_HEADER)
        return None

    async def send_raw_command(
        self, message: str, read_response: bool = True, timeout_s: float = 5.0
    ) -> RawResponse:
        self.sim_raw_log.append(message)
        reply = self._sim_raw_answer(message)
        if not read_response:
            return {"response": None}
        if reply is None or timeout_s < _REPLY_DELAY_S:
            await self.clock.sleep(timeout_s)
            raise CommandTimeoutError(
                f"no reply to {message!r} within {timeout_s:g} s",
                hint="The message was sent and may have taken effect: do not simply send it again. "
                "Only queries the instrument knows are answered, after about 10 ms; send commands "
                "with read_response false, and read 'SYST:ERR?' to see whether a message was accepted.",
            )
        await self.clock.sleep(_REPLY_DELAY_S)
        return {"response": reply}
