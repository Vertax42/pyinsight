# pyinsight

Python interface to LooperRobotics **Insight** series spatial AI cameras — RGB, stereo,
depth, IMU and VIO from one USB device.

Developed and verified end-to-end against an **Insight 7 on firmware 2.1.2**. The vendor's
library is called `libinsight9.so` and every symbol in it is prefixed `insight9_`; the naming
is historical, the library serves the whole series. The device reports its own model as
`insight7` via `GET /api/ota/product-names`.

```python
from pyinsight import Insight

with Insight(enable_imu=False) as cam:
    cam.start()
    snap = cam.wait_for(need=("color", "vio"))

    jpeg = snap.color.data                  # raw MJPEG bytes, 1088x1920
    bgr = snap.color.decode()               # decode only if you need pixels
    pos = (snap.vio.px, snap.vio.py, snap.vio.pz)
    quat = (snap.vio.qx, snap.vio.qy, snap.vio.qz, snap.vio.qw)
```

## Install

```bash
pip install -e .
pyinsight-check-env --hidraw     # library, USB, device nodes, permissions
```

`libinsight9.so` ships inside the package, so nothing else needs to be on disk. The only hard
dependency is numpy; OpenCV is needed for `ColorFrame.decode()`, `rgbview`, and the examples
(`pip install -e '.[cv]'`).

You need read/write access to `/dev/video*` and `/dev/hidraw*` — in practice, membership of
the `video` and `plugdev` groups. Otherwise the camera runs as root only.

## Two ways to read

**Pull** — `latest()` returns a non-blocking snapshot of the newest sample on every stream.
This is what a robot control loop wants; it costs about 1 µs and never waits for a frame.

**Push** — assign `on_image` / `on_imu` / `on_vio` before `start()` for the lowest latency.
These fire on the SDK's capture threads, so keep them short: blocking there drops frames.

Every sample carries `host_time_ns` (stamped when the callback fired, so you can reject stale
data) and `frame_index` (so you can tell a new frame from a repeat of the cached one).

## What the hardware actually does

Measured, not quoted from the datasheet:

| Stream | Format | Size | Rate |
|---|---|---|---|
| RGB | MJPEG | 1088×1920 | 30 fps |
| Stereo | mono8 | 544×1281 (left rows 0:640, right 640:1280, row 1280 is metadata) | 20 fps, settable 20/30/40/50 |
| Depth | Z16, 1 unit = 1 mm | 544×642 (640 valid rows + 2 metadata) | 10 fps |
| IMU | — | — | 400 Hz |
| VIO | pose + quaternion | — | ~98 Hz |

**RGB has exactly one mode.** The USB descriptors report `bNumFrameDescriptors == 1`, and ROS
native mode offers nothing extra. There is no 1280×720 or 640×480 to select, and the NV12
tiers announced in the 2.1.2 release notes are absent on Insight 7. Use
`pyinsight.rgbview.to_landscape()` to crop a landscape frame in software.

**The image is portrait and already upright** — do not rotate it. The lens looks at a tall
slice of the world (86° horizontal against 161° vertical on paper).

**Field of view is smaller than the datasheet suggests.** The delivered image spans
**72.0° × 104.1°** (111.7° diagonal), not 86° × 161° × 190°. The device ships an already
rectified image — distortion coefficients are all zero and `P == K` — and a 190° fisheye
cannot be mapped onto a pinhole model without discarding the extreme angles. Cropping to
landscape costs more: 4:3 keeps 57.2° vertical, 16:9 only 44.5°. `rgbview.effective_fov()`
computes this exactly by projecting the crop bounds through the intrinsics.

## The camera can only be started once per process

The SDK brings the UVC streams up exactly once. After `stop()` — with or without a following
`close()` and re-open — the image threads never deliver another frame, while IMU and VIO come
back normally. This reproduces in plain C++ with no Python involved, so it is the SDK rather
than this binding.

The dangerous part is that it fails silently: a consumer that reconnects gets fresh VIO
alongside an RGB frame frozen at whatever arrived before the restart. `start()` therefore
raises `InsightError` the second time rather than letting that through. **To reacquire the
camera, restart the process.** Pass `allow_restart=True` if you are deliberately testing the
SDK's behaviour.

If your application needs to survive camera loss, supervise it at the process level — run the
capture in a child process and respawn it — rather than reconnecting in-process.

## Two firmware quirks this package handles for you

**Never read calibration while streaming.** The calibration selectors move a 361-byte payload
in 58-byte control chunks. Issuing those while the three video streams saturate the USB bus
makes the transfer time out, and on some hosts that takes the whole xHCI host controller
down with it — observed three times during development, on firmware 2.1.1 and 2.1.2 alike,
each time requiring a PCI rescan or a reboot to recover. `open()` therefore reads calibration
before any stream starts and caches it; `cam.calibration` never touches the device.

The vendor's own `example.cpp` calls `insight9_receive_get_camera_calib()` *after*
`insight9_receive_start()`, which is why it crashes the host on this hardware.

**`camera_params` cannot be round-tripped.** The device reports `decimation == 0`, but every
setter range-checks that field as 1..255 and rejects the whole struct. `set_params()` clamps
it, so read-modify-write behaves:

```python
cam.set_params(RGB, exposure_time=0.008, exposure_gain=6.0, auto_exposure=0)
```

## Device settings over HTTP

In UVC mode the camera still exposes a USB network interface (`169.254.10.1`, hostname
`looper.local`) with a REST API. The two settings that usually matter:

```bash
# Depth is disabled by default to save USB bandwidth. A firmware update resets this.
curl -X POST -H 'Content-Type: application/json' \
     -d '{"enabled": true}' http://169.254.10.1/api/deep-flow

# Stereo frame rate: 20 / 30 / 40 / 50
curl -X POST -H 'Content-Type: application/json' \
     -d '{"fps": "30"}' http://169.254.10.1/api/camera-fps
```

Both restart the camera service, and the device re-enumerates on USB — wait ~20 s.

## Layout

```
src/pyinsight/
  camera.py     Insight, snapshot types
  _ffi.py       ctypes bindings; asserts struct sizes at import
  rgbview.py    portrait -> landscape crop, exact FOV maths
  checkenv.py   pyinsight-check-env
  lib/          vendored libinsight9.so
native/         C++ sources, if you need to rebuild the .so
examples/       live_stats.py, live_preview.py
```

`_ffi.py` asserts the five SDK struct sizes at import time against values measured from the
headers, so an ABI change fails loudly instead of silently returning garbage.

## Third-party contents

`native/` and `src/pyinsight/lib/libinsight9.so` are **not ours**. They come from
LooperRobotics' SDK at <https://github.com/LooperRobotics/insight-sdk>, which is published
publicly but carries no licence file, so its terms are whatever LooperRobotics says they are.
They are bundled here so the package installs without a separate SDK checkout. Copyright in
those files stays with LooperRobotics; if you intend to redistribute this repository or ship
it in a product, check with them first.

Everything under `src/pyinsight/*.py` and `examples/` is original work.

To rebuild the native library:

```bash
cd native && cmake -B build -DCMAKE_BUILD_TYPE=Release && cmake --build build -j
```

The vendored copy takes priority, so point `$PYINSIGHT_LIB` at your build output to test
it, then copy it over `src/pyinsight/lib/libinsight9.so` when you are happy.
