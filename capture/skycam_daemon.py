#!/usr/bin/env python3
"""
skycam_daemon — fixed-cadence sky capture for a Raspberry Pi camera.

Captures one frame every INTERVAL_S seconds (default 2 s) at 1296×729 16:9,
in video mode, into a tmpfs buffer that the uploader drains to the processing
host. Written for the OV5647 sensor (Pi Camera v1) but works on any
picamera2-supported sensor; tune the exposure constants below for yours.

Design goals:
  * Hardware-clocked cadence via picamera2 FrameDurationLimits, not
    time.sleep. Frames arrive on the sensor's VSYNC; jitter sub-ms.
  * Prefer skip over slip: if a frame's processing overruns the slot,
    capture_request() blocks until the next slot — the missed slot is
    dropped, never delayed.
  * Skipped slots are signalled via filename suffix '_postskip' so the
    downstream renderer can optical-flow interpolate the gap if wanted.

Day and night modes:
  * Day: AE on, exposure pinned ≤ ~67 ms by libcamera's internal ceiling.
    The 2 s FrameDurationLimits allows much longer but AE won't push past
    its own 1/15 s limit.
  * Night: AE off, manual ExposureTime up to 2 s (= the frame interval),
    proportional control toward a fixed target brightness so the scene is
    properly exposed rather than stretched-from-noise downstream.

Transition: state machine on AE saturation. 5 consecutive saturated frames
flip day→night; 5 consecutive sub-ceiling frames flip night→day. A 1-hour
lockout after each flip prevents twilight oscillation.

Filename suffix encodes the state: _day / _night (and _day_postskip /
_night_postskip after a missed slot). Downstream rerender uses this label
to drop night hours from the day timelapse.
"""
from __future__ import annotations

import logging
import os
import signal
import sys
import time
from pathlib import Path

from picamera2 import Picamera2

__version__ = "2.2"

INTERVAL_S = 2
# The OV5647's PLL doesn't run exactly off the host clock; measured drift is
# ~200 µs short per 2 s frame (~1 ms cumulative every 5 frames). Open-loop
# compensation: ask for a slightly longer slot so the *actual* cadence
# matches wall-clock 2 s. Future enhancement: closed-loop PID on wall-clock
# lag, nudging FrameDurationLimits per frame.
INTERVAL_US = int(INTERVAL_S * 1_000_000) + 200
SKIP_THRESHOLD_US = int(INTERVAL_US * 1.5)
FRAME_DIR = Path(os.environ.get("SKYCAM_FRAME_DIR", "/var/lib/skycam-buffer/day"))

# Output: 1296×729 16:9. Sourced from the OV5647's mode-1 binned readout
# (1296×972 4:3, full FOV, 2×2 binning halves read noise). raw= pins the
# sensor mode; ScalerCrop selects the top 16:9 of the sensor (2592×1458)
# which the ISP scales down to 1296×729 main. No daemon-side numpy.
# Legacy framing (sky-up, trees at bottom) preserved.
RESOLUTION = (1296, 729)
RAW_SIZE = (1296, 972)
SENSOR_ARRAY = (2592, 1944)  # full active pixel array, OV5647
SCALER_CROP = (0, 0, SENSOR_ARRAY[0], (SENSOR_ARRAY[0] * 9) // 16)
JPEG_QUALITY = int(os.environ.get("SKYCAM_JPEG_QUALITY", "90"))

# Day/night state machine. The clamp at 1/15 s = 66 643 µs is AE's internal
# ceiling on this sensor; anything at/near it means AE can't see brighter.
AE_CLAMP_US = 60_000          # below libcamera's 66 643 µs clamp by safety margin
# Cap manual exposure ~50 ms below the frame slot so libcamera doesn't silently
# clip ExposureTime or extend FrameDuration (sensor needs readout overhead).
# At 2 s interval, 1.95 s is plenty; 2.5% light loss is invisible vs the 30×
# gain over the AE clamp.
MANUAL_MAX_US = INTERVAL_US - 50_000
MANUAL_INITIAL_US = MANUAL_MAX_US
TARGET_BRIGHTNESS = 80.0      # mid-grey-ish; same value v1 used and night frames were beautiful
# Fixed colour gains (red, blue) — AWB disabled. Reasonable daylight starting
# point for OV5647; refine from a measured neutral frame later. Killing AWB
# removes the colour-pulse-following-clouds artefact (AWB chases cloud colour
# temperature) and the chroma-noise speckle on near-black night frames (AWB
# amplifies noise as a colour cast when there's no real signal).
COLOUR_GAINS = (1.8, 1.5)
# libcamera NoiseReductionMode enum values. Day: Fast (cheap, the scene has
# real signal so denoise costs more than it helps). Night: HighQuality, to
# suppress the chroma-noise speckle that shows up as coloured dots on black.
NR_MODE_FAST = 1
NR_MODE_HIGH_QUALITY = 2
HYSTERESIS_FRAMES = 5         # consecutive frames needed to flip state
LOCKOUT_S = 3600              # 1 hour after each flip; suppresses dusk/dawn flapping

# Rate-limit per-frame exposure changes during night-mode proportional
# control. Without this the controller divebombs at dawn: a single
# bright frame yields ratio≈0.4, exposure crashes 60%, next frame is
# under-exposed, ratio swings up to 4×, … producing visibly alternating
# bright/dark JPEGs for ~30 min before the state finally flips to day.
# Clamp the per-frame ratio so it takes several frames to traverse the
# full range. 0.85 / 1.18 ≈ 6× change in 12 frames (≈24 s).
EXP_STEP_DOWN = 0.85
EXP_STEP_UP = 1.18
# After flipping night→day, AE takes several frames to settle from a 2 s manual
# exposure down to daylight. During that settle, ExposureTime reads near the
# manual value (≫ AE_CLAMP_US) and would falsely arm consec_clamped. Ignore
# the clamp signal for this many frames after the flip.
AE_SETTLE_FRAMES = 30


def setup_logging() -> logging.Logger:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    return logging.getLogger("skycam_daemon")


def frame_path_for(sensor_ts_ns: int, postskip: bool, state: str) -> Path:
    # SensorTimestamp is monotonic nanoseconds since boot — not wall clock.
    # Translate to wall-clock epoch ms by anchoring to time.time_ns() once,
    # using the same offset for every frame in this run so the cadence is
    # exact even if NTP nudges wall clock mid-run.
    epoch_ms = sensor_ts_ns_to_epoch_ms(sensor_ts_ns)
    suffix = f"_{state}_postskip" if postskip else f"_{state}"
    # Flat layout: buffer is a transient drain, not browsable. The uploader
    # re-bucketing by date happens on the uploader/receiver side.
    return FRAME_DIR / f"{epoch_ms}{suffix}.jpg"


def frame_brightness(jpeg_path: Path) -> float:
    """Mean luminance of a small thumbnail. ~5-10 ms, memory-light."""
    from PIL import Image
    with Image.open(jpeg_path) as img:
        img.thumbnail((64, 48))
        grey = img.convert("L")
        pixels = grey.getdata()
        return sum(pixels) / len(pixels)


_SENSOR_EPOCH_OFFSET_NS: int | None = None


def sensor_ts_ns_to_epoch_ms(sensor_ts_ns: int) -> int:
    global _SENSOR_EPOCH_OFFSET_NS
    if _SENSOR_EPOCH_OFFSET_NS is None:
        _SENSOR_EPOCH_OFFSET_NS = time.time_ns() - sensor_ts_ns
    return (sensor_ts_ns + _SENSOR_EPOCH_OFFSET_NS) // 1_000_000


def make_camera() -> Picamera2:
    cam = Picamera2()
    cam.options["quality"] = JPEG_QUALITY
    # Video configuration keeps the sensor streaming into a multi-buffer
    # queue. create_still_configuration uses buffer_count=1 which stalls
    # the pipeline between captures and adds ~1 s of housekeeping per
    # frame — fine for one-shot stills, fatal for fixed-cadence timelapse.
    cfg = cam.create_video_configuration(
        main={"size": RESOLUTION, "format": "RGB888"},
        # raw= pins the sensor mode. Without it picamera2 picks 1920×1080
        # (mode 2, sensor-cropped) as the smallest fitting the main and
        # loses peripheral FOV. 1296×972 is mode 1 — full FOV, 2×2 binned.
        raw={"size": RAW_SIZE},
        buffer_count=6,
        controls={
            # Fix cadence at the sensor: min==max forces one frame per
            # INTERVAL_US, hardware-clocked. Must be >= current
            # ExposureTime, which is fine for day (AE keeps exp << 1 s).
            "FrameDurationLimits": (INTERVAL_US, INTERVAL_US),
            # Crop top 16:9 of the sensor before ISP downscale. The crop +
            # binned-mode-resize compose in hardware; no daemon-side work.
            "ScalerCrop": SCALER_CROP,
            "AeEnable": True,
            "AwbEnable": False,
            "ColourGains": COLOUR_GAINS,
            "Saturation": 1.0,
            "NoiseReductionMode": NR_MODE_FAST,
        },
    )
    cam.configure(cfg)
    return cam


def run() -> int:
    log = setup_logging()
    FRAME_DIR.mkdir(parents=True, exist_ok=True)

    running = True

    def stop(_signum, _frame):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    cam = make_camera()
    cam.start()
    log.info(
        f"skycam_daemon v{__version__} up: interval={INTERVAL_S}s dir={FRAME_DIR}"
    )

    last_sensor_ts: int | None = None
    frame_count = 0
    skip_count = 0

    # Day/night state. Starts in day (AE on, as configured by make_camera).
    state = "day"
    manual_exp_us = MANUAL_INITIAL_US   # current manual ExposureTime when state=='night'
    consec_clamped = 0                  # frames in a row at AE clamp (drives day→night)
    consec_subceiling = 0               # frames in a row below AE clamp (drives night→day, controller path)
    consec_bright_night = 0             # frames in a row with bright > TARGET (drives night→day, brightness path)
    last_flip_monotonic = 0.0           # time.monotonic() of last state flip (lockout anchor)
    settle_frames_remaining = 0         # ignore clamp signal for this many frames after a night→day flip

    try:
        while running:
            request = cam.capture_request()
            try:
                md = request.get_metadata()
                sensor_ts = md["SensorTimestamp"]  # ns, monotonic
                exp_us = md.get("ExposureTime", 0)

                postskip = False
                if last_sensor_ts is not None:
                    dt_us = (sensor_ts - last_sensor_ts) // 1000
                    if dt_us > SKIP_THRESHOLD_US:
                        skipped = round(dt_us / INTERVAL_US) - 1
                        skip_count += skipped
                        postskip = True
                        log.warning(
                            f"slot skip: dt={dt_us/1e6:.3f}s "
                            f"(~{skipped} slot(s) missed)"
                        )

                path = frame_path_for(sensor_ts, postskip, state)
                path.parent.mkdir(parents=True, exist_ok=True)
                request.save("main", str(path))
                last_sensor_ts = sensor_ts
                frame_count += 1

                # ---- State machine + manual exposure control ----------
                # AE clamp signal: ExposureTime sitting at/near libcamera's
                # internal 1/15 s ceiling = "AE can't see any brighter".
                # While in night state, ExposureTime is whatever we set
                # manually — so we treat "manual exposure stepped down
                # below the clamp" as the night→day signal.
                ae_saturated = exp_us >= AE_CLAMP_US
                lockout_active = (time.monotonic() - last_flip_monotonic) < LOCKOUT_S

                # During lockout or AE settle, don't accumulate either counter —
                # the state can't flip anyway, and letting counters pre-arm is
                # exactly the flap mechanism we're killing.
                if settle_frames_remaining > 0:
                    settle_frames_remaining -= 1
                    consec_clamped = 0
                    consec_subceiling = 0
                    consec_bright_night = 0
                elif lockout_active:
                    consec_clamped = 0
                    consec_subceiling = 0
                    consec_bright_night = 0
                elif ae_saturated:
                    consec_clamped += 1
                    consec_subceiling = 0
                else:
                    consec_subceiling += 1
                    consec_clamped = 0

                if state == "day":
                    if consec_clamped >= HYSTERESIS_FRAMES and not lockout_active:
                        # Day → night. Flip to manual exposure at MANUAL_INITIAL_US;
                        # proportional control on subsequent frames will steer toward
                        # TARGET_BRIGHTNESS.
                        state = "night"
                        manual_exp_us = MANUAL_INITIAL_US
                        # Re-pin AWB off + ColourGains every transition: the
                        # libcamera IPA can drift colour gains even with
                        # AwbEnable=False at startup. Saturation=0 forces
                        # monochrome — at near-black sensor levels per-channel
                        # noise was producing wild red/blue casts; there's no
                        # real colour information in the night signal anyway.
                        cam.set_controls({
                            "AeEnable": False,
                            "ExposureTime": manual_exp_us,
                            "NoiseReductionMode": NR_MODE_HIGH_QUALITY,
                            "AwbEnable": False,
                            "ColourGains": COLOUR_GAINS,
                            "Saturation": 0.0,
                        })
                        last_flip_monotonic = time.monotonic()
                        log.info(
                            f"state day→night (frame {frame_count}, "
                            f"clamped {consec_clamped}× at {exp_us/1e6:.3f}s); "
                            f"manual exp={manual_exp_us/1e6:.3f}s"
                        )
                        consec_clamped = 0
                        consec_subceiling = 0
                        consec_bright_night = 0
                else:
                    # state == "night": proportional control toward TARGET_BRIGHTNESS.
                    # Read the frame we just wrote (small thumbnail, fast).
                    try:
                        bright = frame_brightness(path)
                    except Exception as e:
                        log.warning(f"brightness read failed: {e}; skipping control update")
                        bright = None

                    if bright is not None and bright > 0:
                        ratio = TARGET_BRIGHTNESS / bright
                        ratio = max(EXP_STEP_DOWN, min(EXP_STEP_UP, ratio))
                        new_exp = int(manual_exp_us * ratio)
                        new_exp = max(AE_CLAMP_US, min(new_exp, MANUAL_MAX_US))
                        if new_exp != manual_exp_us:
                            manual_exp_us = new_exp
                            # Re-pin colour controls on every exposure change.
                            cam.set_controls({
                                "ExposureTime": manual_exp_us,
                                "AwbEnable": False,
                                "ColourGains": COLOUR_GAINS,
                                "Saturation": 0.0,
                            })

                    # Night→day signal — two paths, either is sufficient:
                    #
                    # 1. Controller-driven: proportional control pushed
                    #    manual_exp_us back down to AE_CLAMP_US (scene bright
                    #    enough that AE could handle it). Requires
                    #    consec_subceiling to confirm.
                    # 2. Brightness-driven: frames are already brighter than
                    #    TARGET_BRIGHTNESS for HYSTERESIS_FRAMES consecutive.
                    #    At dawn the controller's bounded-ratio rate-limit
                    #    can't keep up with rising sky, so manual_exp_us
                    #    oscillates well above the clamp while the scene is
                    #    already in daylight. Hand off to AE early instead
                    #    of flapping for 30+ minutes.
                    if bright is not None and bright > TARGET_BRIGHTNESS:
                        consec_bright_night += 1
                    else:
                        consec_bright_night = 0

                    controller_signal = (manual_exp_us <= AE_CLAMP_US
                                         and consec_subceiling >= HYSTERESIS_FRAMES)
                    brightness_signal = consec_bright_night >= HYSTERESIS_FRAMES

                    if ((controller_signal or brightness_signal)
                            and not lockout_active):
                        state = "day"
                        cam.set_controls({
                            "AeEnable": True,
                            "NoiseReductionMode": NR_MODE_FAST,
                            "AwbEnable": False,
                            "ColourGains": COLOUR_GAINS,
                            "Saturation": 1.0,
                        })
                        last_flip_monotonic = time.monotonic()
                        settle_frames_remaining = AE_SETTLE_FRAMES
                        b_str = f"{bright:.1f}" if bright is not None else "n/a"
                        flip_via = "controller" if controller_signal else "brightness"
                        log.info(
                            f"state night→day via {flip_via} (frame {frame_count}, "
                            f"manual exp={manual_exp_us/1e6:.3f}s, "
                            f"bright={b_str}); AE settle={AE_SETTLE_FRAMES} frames"
                        )
                        consec_clamped = 0
                        consec_subceiling = 0
                        consec_bright_night = 0
                # -------------------------------------------------------

                if frame_count == 1 or frame_count % 60 == 0:
                    # Save latency = how long the JPEG encode + disk
                    # write took. If this approaches INTERVAL_S we're
                    # about to start eating into the buffer queue.
                    save_ms = (time.time_ns() - sensor_ts - _SENSOR_EPOCH_OFFSET_NS) / 1e6
                    log.info(
                        f"frames={frame_count} skips={skip_count} "
                        f"state={state} exp={exp_us/1e6:.3f}s "
                        f"save_lag_ms={save_ms:.0f}"
                    )
            finally:
                request.release()
    finally:
        cam.stop()
        log.info(f"stopped: frames={frame_count} skips={skip_count}")

    return 0


if __name__ == "__main__":
    sys.exit(run())
