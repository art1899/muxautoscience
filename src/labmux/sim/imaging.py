"""Simulated automated microscope / plate imager.

An inverted microscope with a motorised stage, an objective turret, a filter
wheel with LED illumination and a camera.  Every part that moves takes its
time on the simulated clock: the stage travels between wells at a fixed
speed, the turret and the filter wheel take a fixed time to change, the
focus drive moves at a fixed speed and an autofocus sweep takes a fixed time.

The focus model is the one a collision check needs: ``focus_z_mm`` is the
height of the front lens of the objective in place, the bottom of the plate
is at ``imaging_sample_z_mm``, and an objective is in focus one working
distance below it.  A position at which the lens would touch the plate is
refused.  The plate is not perfectly flat: a small tilt drawn from the seeded
generator moves the best focus from well to well, which autofocus finds.

No pixels are produced: the image "file" is a ``sim://`` URI, and what was
captured is recorded in ``sim_imaging_images`` for tests and for the demo.

A capture is laid out on the simulated clock as it goes: every step ends at a
point on that timeline, and the command waits for the clock to reach it, so
that timers firing late in real time (very late in simulated time when
``time_scale`` is large) do not add up from step to step.  The focus drive's
position during a move is computed from the clock when the move is cut short.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from labmux.capabilities.imaging import ImageResult, Imaging
from labmux.capabilities.types import PLATE_LAYOUTS, check_wells, well_position
from labmux.errors import CommandStoppedError, InterlockError, InvalidParametersError
from labmux.jobs import report_progress
from labmux.sim.limits import driver_param

if TYPE_CHECKING:
    import random

    from pydantic import BaseModel

    from labmux.sim.base import SimClock

__all__ = ["SimImaging"]

_CHANNELS = ["brightfield", "dapi", "gfp", "rfp"]
# Objective name -> working distance (mm) of a typical long-working-distance plan objective.
_OBJECTIVES = {"4x": 17.0, "10x": 10.0, "20x": 7.0, "40x": 2.7}
# The front lens must stay this far from the plate bottom.
_CLEARANCE_MM = 0.1
# Exposure the instrument chooses when none is given: brightfield is bright, fluorescence dim.
_AUTO_EXPOSURE_S = {"brightfield": 0.005}
_AUTO_EXPOSURE_FLUORESCENCE_S = 0.1
# Height of the plate bottom in focus-drive coordinates where nothing else says.
_SAMPLE_Z_MM = 10.0
#: The widest focus range the capability's parameter takes; narrower published limits are the drive's.
_FOCUS_SCALE_MAX_MM = 100.0
#: Floor for speeds taken from the options, so that a zero cannot divide.
_TINY = 1e-9
#: A capture looks this often (simulated seconds) whether something else has stopped it.
_POLL_S = 1.0


def _magnification(objective: str) -> float:
    """10 for '10x'; 1 for a name without a number."""
    digits = "".join(ch for ch in objective if ch.isdigit() or ch == ".")
    try:
        return float(digits) if digits else 1.0
    except ValueError:
        return 1.0


def _working_distance_mm(objective: str) -> float:
    """Working distance of an objective known only by its name: shorter the higher it magnifies."""
    known = _OBJECTIVES.get(objective)
    return known if known is not None else min(20.0, max(0.2, 40.0 / _magnification(objective)))


class SimImaging(Imaging):
    """Simulated inverted plate-imaging microscope with an LED filter cube wheel and a CMOS camera.

    ``capture_image`` moves the stage to the well (``imaging_stage_mm_s`` plus
    a settle of 0.2 s), changes the objective (``imaging_turret_s``) and the
    channel (``imaging_filter_s``), moves the focus (``imaging_focus_mm_s``)
    and autofocuses (``imaging_autofocus_s``) as asked, then opens the shutter
    and switches the illumination on for the exposure, and stores the image
    (``imaging_readout_s``).  Exposure left out is chosen by the instrument (5
    ms brightfield, 100 ms fluorescence, after a 0.2 s metering frame); gain
    left out is 1.  Optical channel, objective, well and focus left out stay
    as they are; the stage starts at its home, over no well.  Refused: a
    channel or objective the instrument does not have, a well that the plate
    on the stage does not have (or any well with no plate), an autofocus with
    no plate, and a focus position at which the front lens would not stay 0.1
    mm clear of the lowest point of the plate's bottom, whichever well is in
    view; the autofocus keeps to that range too, and reports - through the
    image record's ``in_focus`` - an objective whose focus lies beyond it.
    ``stop_acquisition``, ``stop()`` and cancelling close the shutter, switch
    the illumination off, stop the stage where it is (over no well, if it was
    travelling) and the focus drive where it has got to; no image is stored
    and a running capture raises ``CommandStoppedError`` - within a simulated
    second of a stop.  Light that is hazardous while the enclosure is open is a
    matter for the composed instrument's ``precheck`` and ``risks``.

    The channels and objectives on offer are the options'; without them,
    the names that the device publishes for ``optical_channel`` and
    ``objective`` (``allowed``), and the built-in ones where it publishes
    none.  Likewise the plate bottom is at ``imaging_sample_z_mm``; without
    that option its lowest corner is 0.1 mm above the top of the published
    ``focus_z_mm`` range where the device narrowed it, and the bottom is at
    10 mm otherwise.  So a generic twin accepts exactly the names and focus
    positions that the driver it stands in for accepts.

    Simulation state:
        sim_reader_plate_present: whether a plate is on the stage (shared with the plate-reader
            mixins, so that an imaging reader has one plate).
        sim_reader_plate_format: format of that plate (shared likewise).
        sim_imaging_channel, sim_imaging_objective: the channel and objective in place (on connect
            the first on offer, should the one in place not be on offer).
        sim_imaging_well: well in view, or None (home, or stopped between wells).
        sim_imaging_focus_z_mm: position of the focus drive (front lens height, mm); during a move,
            where the move started.
        sim_imaging_focus_move: (from mm, to mm, simulated start time s, speed mm/s) of a focus
            move under way, or None.
        sim_imaging_tilt_mm: (per column, per row) change of the plate bottom height (mm).
        sim_imaging_shutter_open, sim_imaging_illumination_on, sim_imaging_stage_moving: hardware state.
        sim_imaging_images: one record per stored image (uri, channel, objective, well, focus_z_mm,
            in_focus, exposure_s, gain, taken_at).
        sim_imaging_run: incremented by every capture and every stop; a capture whose number is no
            longer current has been ended.

    Options:
        plate_format (96): format of the plate on the stage.
        imaging_channels (none): optical channels; without it the published names, or brightfield,
            dapi, gfp, rfp.
        imaging_objectives (none): objective -> working distance (mm); the magnification is the
            number in the name.  Without it the published names (working distance from the
            magnification), or {'4x': 17.0, '10x': 10.0, '20x': 7.0, '40x': 2.7}.
        imaging_sample_z_mm (none): height of the plate bottom (at A1) in focus-drive coordinates;
            without it the plate's lowest corner is 0.1 mm above the published ``focus_z_mm``
            maximum where that is narrowed, else the bottom is at 10.
        imaging_width_px (2048), imaging_height_px (1536), imaging_camera_pixel_um (3.45): camera.
        imaging_stage_mm_s (25.0), imaging_turret_s (2.0), imaging_filter_s (0.3),
        imaging_focus_mm_s (2.0), imaging_autofocus_s (1.5), imaging_readout_s (0.1): timing.
    """

    if TYPE_CHECKING:  # provided by SimDevice, which every simulated device derives from
        clock: SimClock
        options: BaseModel
        rng: random.Random
        id: str

    def sim_init(self) -> None:
        self.sim_reader_plate_present = True
        self.sim_reader_plate_format = int(getattr(self.options, "plate_format", 96))
        self.sim_imaging_channel = self._sim_imaging_channels()[0]
        self.sim_imaging_objective = next(iter(self._sim_imaging_objectives()))
        self.sim_imaging_well: str | None = None
        self.sim_imaging_focus_z_mm = 0.0
        self.sim_imaging_focus_move: tuple[float, float, float, float] | None = None
        self.sim_imaging_tilt_mm = (self.rng.gauss(0.0, 0.002), self.rng.gauss(0.0, 0.002))
        self.sim_imaging_shutter_open = False
        self.sim_imaging_illumination_on = False
        self.sim_imaging_stage_moving = False
        self.sim_imaging_images: list[dict[str, Any]] = []
        self.sim_imaging_run = 0

    async def sim_connect(self) -> None:
        # The names on offer are final only now (limits are applied after sim_init has run).
        channels = self._sim_imaging_channels()
        if self.sim_imaging_channel not in channels:
            self.sim_imaging_channel = channels[0]
        objectives = self._sim_imaging_objectives()
        if self.sim_imaging_objective not in objectives:
            self.sim_imaging_objective = next(iter(objectives))

    async def sim_stop(self) -> None:
        self._sim_imaging_halt()
        self.sim_imaging_run += 1

    async def sim_precheck(self, command: str, params: Mapping[str, Any]) -> None:
        if command == "capture_image":
            self._sim_imaging_check(
                params.get("optical_channel"),
                params.get("objective"),
                params.get("well"),
                params.get("focus_z_mm"),
                bool(params.get("autofocus", False)),
            )

    # -- the model -------------------------------------------------------------

    def _sim_imaging_channels(self) -> list[str]:
        given = getattr(self.options, "imaging_channels", None)
        if given:
            return [str(name) for name in given]
        published = driver_param(self, "capture_image", "optical_channel").get("enum")
        return [str(name) for name in published] if published else list(_CHANNELS)

    def _sim_imaging_objectives(self) -> dict[str, float]:
        given = getattr(self.options, "imaging_objectives", None)
        if given:
            return {str(name): float(distance) for name, distance in dict(given).items()}
        published = driver_param(self, "capture_image", "objective").get("enum")
        if published:
            return {str(name): _working_distance_mm(str(name)) for name in published}
        return dict(_OBJECTIVES)

    def _sim_imaging_sag_mm(self) -> float:
        """How far the lowest corner of the tilted plate bottom lies below its corner at A1 (0 or less)."""
        layout = PLATE_LAYOUTS.get(self.sim_reader_plate_format) if self.sim_reader_plate_present else None
        if layout is None:
            return 0.0
        rows, columns = layout
        return min(0.0, self.sim_imaging_tilt_mm[0] * (columns - 1)) + min(
            0.0, self.sim_imaging_tilt_mm[1] * (rows - 1)
        )

    def _sim_imaging_sample_z(self, well: str | None) -> float:
        """Height of the plate bottom under ``well`` (the plate is slightly tilted); at A1 for None."""
        given = getattr(self.options, "imaging_sample_z_mm", None)
        if given is not None:
            z = float(given)
        else:
            top = float(driver_param(self, "capture_image", "focus_z_mm").get("maximum", _FOCUS_SCALE_MAX_MM))
            if top < _FOCUS_SCALE_MAX_MM:
                # A drive whose range was narrowed ends just below the plate - that is what the limit
                # is for - so the lowest corner of the plate is put there, and A1 as much higher as
                # the plate is tilted: the whole published range stays clear of the plate.
                z = top + _CLEARANCE_MM - self._sim_imaging_sag_mm()
            else:
                z = _SAMPLE_Z_MM
        if well is None:
            return z
        row, column = well_position(well)
        return z + self.sim_imaging_tilt_mm[0] * column + self.sim_imaging_tilt_mm[1] * row

    def _sim_imaging_focus_limit(self) -> float:
        """Highest focus position at which the front lens is clear of the plate, whichever well is in view."""
        return self._sim_imaging_sample_z(None) + self._sim_imaging_sag_mm() - _CLEARANCE_MM

    def sim_imaging_best_focus_mm(self, objective: str | None = None, well: str | None = None) -> float:
        """Focus position at which ``objective`` (default: the one in place) is in focus at ``well``."""
        name = objective if objective is not None else self.sim_imaging_objective
        distance = self._sim_imaging_objectives().get(name)
        if distance is None:
            distance = _working_distance_mm(name)
        return self._sim_imaging_sample_z(well) - distance

    def _sim_imaging_check(
        self,
        channel: str | None,
        objective: str | None,
        well: str | None,
        focus_z_mm: float | None,
        autofocus: bool = False,
    ) -> None:
        channels = self._sim_imaging_channels()
        if channel is not None and channel not in channels:
            raise InvalidParametersError(
                f"this imager has no optical channel {channel!r}",
                hint=f"Use one of optical_channels: {', '.join(channels)}.",
            )
        objectives = self._sim_imaging_objectives()
        if objective is not None and objective not in objectives:
            raise InvalidParametersError(
                f"this imager has no objective {objective!r}",
                hint=f"Use one of objectives: {', '.join(objectives)}.",
            )
        if well is not None:
            if not self.sim_reader_plate_present:
                raise InterlockError(
                    f"there is no plate on the stage, so there is no well {well}",
                    hint="Put the plate on the stage, or omit well to image where the stage is.",
                )
            check_wells([well], self.sim_reader_plate_format)
        if autofocus and not self.sim_reader_plate_present:
            raise InterlockError(
                "there is no plate on the stage for the autofocus to find",
                hint="Put the plate on the stage, or capture without autofocus.",
            )
        if focus_z_mm is not None:
            limit = self._sim_imaging_focus_limit()
            # A hair of tolerance, so that the top of a published range is not lost to rounding.
            if focus_z_mm > limit + 1e-9:
                lens = objective if objective is not None else self.sim_imaging_objective
                raise InvalidParametersError(
                    f"focus_z_mm {focus_z_mm:g} would drive the {lens} objective into the plate "
                    f"(the highest safe position is {limit:.3f} mm)",
                    hint=f"The {lens} objective is in focus near "
                    f"{self.sim_imaging_best_focus_mm(lens, well):.2f} mm; use a lower focus_z_mm, or "
                    "autofocus=true without focus_z_mm.",
                )

    def _sim_imaging_halt(self) -> None:
        """Close the shutter, switch the illumination off, stop the stage and the focus drive where they are."""
        self.sim_imaging_shutter_open = False
        self.sim_imaging_illumination_on = False
        if self.sim_imaging_stage_moving:
            self.sim_imaging_well = None
            self.sim_imaging_stage_moving = False
        move = self.sim_imaging_focus_move
        if move is not None:
            start, target, started_at, speed = move
            travelled = min(abs(target - start), speed * max(0.0, self.clock.now() - started_at))
            self.sim_imaging_focus_z_mm = round(start + math.copysign(travelled, target - start), 4)
            self.sim_imaging_focus_move = None

    async def _sim_imaging_wait_until(self, run: int, due: float, fraction: float, message: str) -> None:
        """Wait until the simulated clock reads ``due``; raise if the capture is stopped before that."""
        report_progress(fraction, message)
        waited = False
        while True:
            if self.sim_imaging_run != run:
                raise CommandStoppedError(
                    f"the acquisition was stopped at the step '{message}', before the image was stored",
                    hint="Something stopped the imager (stop_acquisition, a stop, or another capture "
                    "started on it). No image was stored. Take it again when ready.",
                )
            left = due - self.clock.now()
            if left <= 0 and waited:
                return
            # In short stretches, so that a stop ends the command within a second however long the step.
            # Once even when the timeline is already behind the clock (a very large time_scale):
            # waiting is where a cancellation or a stop gets its turn.
            await self.clock.sleep(max(0.0, min(left, _POLL_S)))
            waited = True

    async def _sim_imaging_drive_focus(
        self, run: int, target_mm: float, due: float, fraction: float, message: str
    ) -> float:
        """Move the focus drive to ``target_mm``; returns the point on the timeline at which it arrives."""
        start = self.sim_imaging_focus_z_mm
        speed = max(_TINY, float(getattr(self.options, "imaging_focus_mm_s", 2.0)))
        self.sim_imaging_focus_move = (start, target_mm, due, speed)
        due += abs(target_mm - start) / speed
        await self._sim_imaging_wait_until(run, due, fraction, message)
        self.sim_imaging_focus_z_mm = target_mm
        self.sim_imaging_focus_move = None
        return due

    def _sim_imaging_travel_s(self, well: str) -> float:
        """Stage travel time to ``well`` from where the stage is (home is above A1)."""
        _rows, columns = PLATE_LAYOUTS[self.sim_reader_plate_format]
        pitch_mm = 108.0 / columns
        here = well_position(self.sim_imaging_well) if self.sim_imaging_well is not None else (0, 0)
        there = well_position(well)
        distance = pitch_mm * math.hypot(there[0] - here[0], there[1] - here[1])
        return distance / max(_TINY, float(getattr(self.options, "imaging_stage_mm_s", 25.0))) + 0.2

    # -- commands and properties ----------------------------------------------

    async def capture_image(
        self,
        exposure_s: float | None = None,
        gain: float | None = None,
        optical_channel: str | None = None,
        objective: str | None = None,
        well: str | None = None,
        focus_z_mm: float | None = None,
        autofocus: bool = False,
    ) -> ImageResult:
        """Set up as asked, expose, and store one image."""
        self._sim_imaging_check(optical_channel, objective, well, focus_z_mm, autofocus)
        self._sim_imaging_halt()  # whatever an earlier capture was doing ends here
        self.sim_imaging_run += 1
        run = self.sim_imaging_run
        due = self.clock.now()  # the capture's timeline: each step ends at a point on the simulated clock
        try:
            if well is not None and well != self.sim_imaging_well:
                self.sim_imaging_stage_moving = True
                due += self._sim_imaging_travel_s(well)
                await self._sim_imaging_wait_until(run, due, 0.0, f"moving to {well}")
                self.sim_imaging_stage_moving = False
                self.sim_imaging_well = well
            if objective is not None and objective != self.sim_imaging_objective:
                due += float(getattr(self.options, "imaging_turret_s", 2.0))
                await self._sim_imaging_wait_until(run, due, 0.2, f"objective {objective}")
                self.sim_imaging_objective = objective
            if optical_channel is not None and optical_channel != self.sim_imaging_channel:
                due += float(getattr(self.options, "imaging_filter_s", 0.3))
                await self._sim_imaging_wait_until(run, due, 0.3, f"channel {optical_channel}")
                self.sim_imaging_channel = optical_channel
            if focus_z_mm is not None:
                due = await self._sim_imaging_drive_focus(run, float(focus_z_mm), due, 0.4, "focusing")
            if autofocus:
                # The autofocus keeps to the drive's safe range: an objective whose working distance
                # is shorter than the clearance is left just clear of the plate, out of focus.
                best = min(
                    round(self.sim_imaging_best_focus_mm(None, self.sim_imaging_well), 4),
                    self._sim_imaging_focus_limit(),
                )
                due = await self._sim_imaging_drive_focus(run, best, due, 0.5, "autofocus")
                due += float(getattr(self.options, "imaging_autofocus_s", 1.5))
                await self._sim_imaging_wait_until(run, due, 0.55, "autofocus")
            exposure = exposure_s
            if exposure is None:
                due += 0.2
                await self._sim_imaging_wait_until(run, due, 0.6, "metering")
                exposure = _AUTO_EXPOSURE_S.get(self.sim_imaging_channel, _AUTO_EXPOSURE_FLUORESCENCE_S)
            self.sim_imaging_shutter_open = True
            self.sim_imaging_illumination_on = True
            taken_at = due
            due += exposure
            await self._sim_imaging_wait_until(run, due, 0.7, f"exposing {exposure:g} s")
            self.sim_imaging_shutter_open = False
            self.sim_imaging_illumination_on = False
            due += float(getattr(self.options, "imaging_readout_s", 0.1))
            await self._sim_imaging_wait_until(run, due, 0.9, "storing the image")
        except BaseException:
            # Cancelled or stopped: no image, shutter closed, light off, stage and focus halted where
            # they are.  After a stop from elsewhere a newer capture may be under way: leave it alone.
            if self.sim_imaging_run == run:
                self._sim_imaging_halt()
            raise
        width = int(getattr(self.options, "imaging_width_px", 2048))
        height = int(getattr(self.options, "imaging_height_px", 1536))
        magnification = _magnification(self.sim_imaging_objective)
        pixel_um = float(getattr(self.options, "imaging_camera_pixel_um", 3.45)) / magnification
        index = len(self.sim_imaging_images) + 1
        place = self.sim_imaging_well or "stage"
        uri = f"sim://{self.id}/images/{index:05d}_{place}_{self.sim_imaging_channel}.tif"
        best = self.sim_imaging_best_focus_mm(None, self.sim_imaging_well)
        # Depth of field shrinks with magnification: roughly 0.1 mm / magnification.
        in_focus = abs(self.sim_imaging_focus_z_mm - best) <= 0.1 / magnification + 0.005
        self.sim_imaging_images.append(
            {
                "uri": uri,
                "channel": self.sim_imaging_channel,
                "objective": self.sim_imaging_objective,
                "well": self.sim_imaging_well,
                "focus_z_mm": self.sim_imaging_focus_z_mm,
                "in_focus": in_focus,
                "exposure_s": float(exposure),
                "gain": float(gain) if gain is not None else 1.0,
                "taken_at": taken_at,
            }
        )
        report_progress(1.0, "stored")
        return {
            "artifact_uri": uri,
            "width_px": width,
            "height_px": height,
            "pixel_size_um": round(pixel_um, 4),
            "exposure_s": float(exposure),
            "gain": float(gain) if gain is not None else 1.0,
        }

    async def stop_acquisition(self) -> None:
        self._sim_imaging_halt()
        self.sim_imaging_run += 1

    async def optical_channels(self) -> list[str]:
        return self._sim_imaging_channels()

    async def objectives(self) -> list[str]:
        return list(self._sim_imaging_objectives())

    async def current_optical_channel(self) -> str | None:
        return self.sim_imaging_channel

    async def current_objective(self) -> str | None:
        return self.sim_imaging_objective

    async def focus_z_mm(self) -> float | None:
        """Where the focus drive is, also part-way through a move; changes nothing."""
        move = self.sim_imaging_focus_move
        if move is None:
            return round(self.sim_imaging_focus_z_mm, 4)
        start, target, started_at, speed = move
        travelled = min(abs(target - start), speed * max(0.0, self.clock.now() - started_at))
        return round(start + math.copysign(travelled, target - start), 4)

    async def stage_well(self) -> str | None:
        return None if self.sim_imaging_stage_moving else self.sim_imaging_well
