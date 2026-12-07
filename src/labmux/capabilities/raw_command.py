"""Raw passthrough: the escape hatch."""

from __future__ import annotations

from typing import Annotated

from pydantic import Field
from typing_extensions import TypedDict

from labmux.capability import Capability, Q, command, result_type
from labmux.model import Risk

__all__ = ["RawCommand", "RawResponse"]


@result_type
class RawResponse(TypedDict):
    """The instrument's answer to a raw message."""

    response: Annotated[
        str | None, Q(description="What the instrument sent back; null when no reply was read.")
    ]


class RawCommand(Capability):
    """Send one raw protocol message (SCPI, a vendor's ASCII command) straight to the instrument.

    This bypasses everything that makes the rest of labmux safe - typed
    parameters, units, limits, risk levels - so it is fenced in three ways: it
    is *opt-in* (absent unless the lab configuration enables it for a device),
    it is high risk, and a person is asked every single time, shown the exact
    text.  It exists for commissioning an instrument and for the rare
    operation no capability covers yet; anything done regularly deserves a
    proper command.

    Operators: enable it per device with ``enable: [send_raw_command]``, and
    consider pinning it to known messages with a limit such as
    ``limits: {send_raw_command: {message: {allowed: ["*IDN?", "SYST:ERR?"]}}}``.
    """

    capability_id = "raw_command"

    @command(risk=Risk.HIGH, always_confirm=True, opt_in=True)
    async def send_raw_command(
        self,
        message: Annotated[
            str,
            Field(
                min_length=1,
                max_length=2000,
                description="The exact text to send, without the line terminator.",
            ),
        ],
        read_response: Annotated[bool, Q(description="Wait for one reply and return it.")] = True,
        timeout_s: Annotated[float, Q(gt=0, le=120, description="How long to wait for the reply.")] = 5.0,
    ) -> RawResponse:
        """Send a raw message to the instrument, unchecked, and return its reply.

        labmux cannot tell what the message does. A person approves each one.
        With read_response true, a reply that does not come within timeout_s is a
        timeout error - the message was sent all the same and may have taken
        effect, so read the instrument's state back before sending it again. Use
        read_response false for messages the instrument does not answer.
        """
