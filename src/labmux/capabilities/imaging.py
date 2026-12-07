"""Imaging with cameras, plate imagers and microscopes."""

from __future__ import annotations

from typing import Annotated, NotRequired

from typing_extensions import TypedDict

from labmux.capabilities.types import Name, Well
from labmux.capability import Capability, Q, command, prop, result_type
from labmux.model import Risk

__all__ = ["ImageResult", "Imaging"]


@result_type
class ImageResult(TypedDict):
    """One captured image: where its file is, and its size."""

    artifact_uri: Annotated[
        str, Q(description="Where the image file is; the pixels are never returned inline.")
    ]
    width_px: Annotated[int, Q(description="Width of the image.")]
    height_px: Annotated[int, Q(description="Height of the image.")]
    pixel_size_um: NotRequired[
        Annotated[
            float | None,
            Q(description="Distance in the sample that one pixel covers, if the instrument knows it."),
        ]
    ]
    exposure_s: NotRequired[
        Annotated[float | None, Q(description="Exposure time actually used, if the instrument reports it.")]
    ]
    gain: NotRequired[
        Annotated[
            float | None,
            Q(unit="1", description="Camera gain actually used, if the instrument reports it."),
        ]
    ]


class Imaging(Capability):
    """Capture an image with a camera, plate imager or microscope.

    ``capture_image`` takes one image and stores it as a file; the result says
    where the file is and how large the image is, and never contains the
    pixels.  Every setting is optional.  Exposure and gain that are left out
    are chosen by the instrument; objective, optical channel, well and focus
    that are left out stay as they are, so a series of images can change one
    thing at a time.  ``optical_channels`` and ``objectives`` list the names
    that ``optical_channel`` and ``objective`` accept.  For a time lapse,
    several wells or several channels, call it once per image.  To end an
    acquisition early, cancel it or call ``stop_acquisition``: either way the
    shutters close, the illumination goes off and the stage stops.

    Driver authors: publish the fixed vocabulary (``optical_channels``,
    ``objectives``) and narrow the matching parameters with ``allowed``;
    narrow ``exposure_s``, ``gain`` and ``focus_z_mm`` to the camera and the
    focus drive (``limits``); drop what the instrument lacks - a fixed camera
    has no objective, well or focus (``unsupported_params``).  Refuse - in
    ``precheck`` - a well that the plate on the stage does not have, a focus
    position that would drive the objective into the sample, and illumination
    that is hazardous (UV, laser) while the enclosure is open; raise the risk
    of ``capture_image`` (``risks``) where such light can reach people.
    ``stop()``, ``stop_acquisition`` and a cancelled ``capture_image`` should
    all close the shutters, switch the illumination off and stop the stage.
    Publish what is in place - ``current_optical_channel``,
    ``current_objective``, ``focus_z_mm``, ``stage_well`` - wherever the
    instrument reports it, so that leaving a parameter out to keep the
    current setting is a choice a caller can make.
    """

    capability_id = "imaging"

    @command(risk=Risk.LOW, long_running=True)
    async def capture_image(
        self,
        exposure_s: Annotated[
            float | None,
            Q(
                gt=0,
                le=3600,
                description="Time the camera collects light, with the illumination on. Omit for the instrument's default or automatic exposure.",
            ),
        ] = None,
        gain: Annotated[
            float | None,
            Q(
                ge=0,
                le=1000,
                description="Camera gain, on the instrument's own scale: higher brightens the image and adds noise. Omit for the instrument's default.",
            ),
        ] = None,
        optical_channel: Annotated[
            Name | None,
            Q(
                description="Illumination and filter setting to image with, as named in optical_channels (such as 'brightfield' or 'gfp'). Omit to keep the current one."
            ),
        ] = None,
        objective: Annotated[
            Name | None,
            Q(
                description="Objective to image through, as named in objectives (such as '10x'). Omit to keep the one in place."
            ),
        ] = None,
        well: Annotated[
            Well | None,
            Q(
                description="Well of the plate on the stage to move into view before the image is taken. Omit to image where the stage is."
            ),
        ] = None,
        focus_z_mm: Annotated[
            float | None,
            Q(
                ge=-100,
                le=100,
                description="Position of the focus drive along the optical axis, in the instrument's own coordinates. Omit to keep the current focus.",
            ),
        ] = None,
        autofocus: Annotated[
            bool,
            Q(
                description="Let the instrument find the focus by itself before the exposure, starting from focus_z_mm if that is given."
            ),
        ] = False,
    ) -> ImageResult:
        """Take one image and store it as a file.

        Before the exposure the instrument does what the parameters ask for: move
        the stage to the well, change the objective and the optical channel,
        focus. Returns when the file is stored; the result says where it is and
        never contains the pixels. Cancelling closes the shutters, switches the
        illumination off and stops the stage, and no image is stored. Refused for
        an optical channel or objective that the instrument does not have, for a
        well that the plate on the stage does not have (which plate that is
        belongs to the device's configuration), and for a focus position that is
        not safe with the objective the image is taken through.
        """

    @command(risk=Risk.LOW, stop=True, optional=True)
    async def stop_acquisition(self) -> None:
        """Close the shutters, switch illumination off and halt the stage. An image being taken is lost."""

    @prop(optional=True)
    async def optical_channels(self) -> list[str]:
        """The illumination and filter settings on offer, as accepted by capture_image."""

    @prop(optional=True)
    async def objectives(self) -> list[str]:
        """The objectives installed, as accepted by capture_image."""

    @prop(optional=True)
    async def current_optical_channel(self) -> str | None:
        """The illumination and filter setting in place, as named in optical_channels; null where the instrument cannot tell."""

    @prop(optional=True)
    async def current_objective(self) -> str | None:
        """The objective in place, as named in objectives; null where the instrument cannot tell."""

    @prop(optional=True)
    async def focus_z_mm(self) -> float | None:
        """Where the focus drive is now, in the coordinates capture_image's focus_z_mm takes; null where unknown."""

    @prop(optional=True)
    async def stage_well(self) -> str | None:
        """The well in view; null at the stage's home position, after a stop between wells, or where unknown."""
