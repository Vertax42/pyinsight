#!/usr/bin/env python3
"""Live OpenCV preview of every Insight stream.

    python3 examples/live_preview.py            # all three windows
    python3 examples/live_preview.py --no-rgb   # skip the MJPEG decode

Keys:  q / ESC  quit        d  cycle depth colourmap range
       s        save the current frames as PNG in ./snapshots

Threading note: the SDK invokes callbacks from its own capture threads, and
OpenCV's HighGUI is not safe to call from them. The callbacks therefore only
stash the newest frame under a lock, and every cv2 call happens on the main
thread's loop below.

Geometry notes, measured on an Insight 7:
  * RGB   1088x1920 MJPEG - portrait, and already the right way up: the scene
                            appears upright in the raw frame, so nothing here
                            rotates it. The datasheet's 86 deg horizontal against
                            161 deg vertical says the same thing - this camera
                            genuinely looks at a tall slice of the world.
  * Stereo 544x1281 GREY  - left rows 0:640, right rows 640:1280, row 1280 is
                            metadata (not image data).
  * Depth  544x642  Z16   - 640 valid rows, 2 trailing metadata rows, 1 unit = 1 mm.

Use pyinsight.rgbview.to_landscape() if you need a conventional landscape
frame; it crops out of the tall frame and costs vertical field of view.
"""
import argparse
import os
import sys
import threading
import time

import cv2
import numpy as np

from pyinsight import Insight

STEREO_ROWS = 640          # per eye
DEPTH_ROWS = 640           # valid rows, excluding the 2 metadata rows
DEPTH_RANGES = [(300, 3000), (200, 1500), (500, 6000)]

_lock = threading.Lock()
_latest = {}
_counts = {}


def _on_image(frame):
    with _lock:
        _latest[frame.name] = frame
        _counts[frame.name] = _counts.get(frame.name, 0) + 1


def _fit(img, max_w=960, max_h=540):
    h, w = img.shape[:2]
    s = min(max_w / w, max_h / h, 1.0)
    return cv2.resize(img, (int(w * s), int(h * s)), interpolation=cv2.INTER_AREA) if s < 1 else img


def _label(img, text):
    if img.ndim == 2:
        img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
    cv2.putText(img, text, (8, 22), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 0), 3, cv2.LINE_AA)
    cv2.putText(img, text, (8, 22), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 128), 1, cv2.LINE_AA)
    return img


def render_rgb(frame, fps):
    bgr = frame.decode()
    if bgr is None:
        return None
    return _label(_fit(bgr), f"RGB  {frame.width}x{frame.height} MJPEG  {fps:.1f} fps")


def render_stereo(frame, fps):
    a = frame.array
    left, right = a[:STEREO_ROWS], a[STEREO_ROWS:STEREO_ROWS * 2]
    pair = np.hstack([left, right])
    return _label(_fit(pair, max_w=1200), f"STEREO  L|R  {fps:.1f} fps")


def render_depth(frame, fps, lo, hi):
    z = frame.array[:DEPTH_ROWS].astype(np.float32)
    valid = z > 0
    norm = np.clip((z - lo) / max(hi - lo, 1), 0, 1)
    vis = cv2.applyColorMap((norm * 255).astype(np.uint8), cv2.COLORMAP_JET)
    vis[~valid] = 0                                   # holes stay black

    cy, cx = DEPTH_ROWS // 2, frame.width // 2
    centre = frame.array[cy, cx]
    txt = (f"DEPTH  {lo}-{hi} mm  {fps:.1f} fps  "
           f"centre={centre} mm  valid={100 * valid.mean():.1f}%")
    return _label(_fit(vis), txt)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-rgb", action="store_true", help="skip RGB (avoids the JPEG decode)")
    ap.add_argument("--no-stereo", action="store_true")
    ap.add_argument("--no-depth", action="store_true")
    args = ap.parse_args()

    if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        sys.exit("No display available. Run with an X/Wayland session, or use live_stats.py.")

    depth_range = 0
    fps = {}
    last_tick = time.time()
    prev_counts = {}

    with Insight() as cam:
        for name, c in cam.calibration.items():
            print(f"calib {name:5s}: {c.width}x{c.height} fx={c.fx:.2f} cx={c.cx:.2f} cy={c.cy:.2f}")
        cam.on_image = _on_image
        cam.start()
        print("\npreview running - press q in a window to quit\n")

        try:
            while True:
                now = time.time()
                if now - last_tick >= 1.0:
                    with _lock:
                        for k, v in _counts.items():
                            fps[k] = (v - prev_counts.get(k, 0)) / (now - last_tick)
                        prev_counts = dict(_counts)
                    last_tick = now

                with _lock:
                    snap = dict(_latest)

                if not args.no_rgb and "rgb" in snap:
                    img = render_rgb(snap["rgb"], fps.get("rgb", 0))
                    if img is not None:
                        cv2.imshow("Insight - RGB", img)
                if not args.no_stereo and "grey" in snap:
                    cv2.imshow("Insight - Stereo", render_stereo(snap["grey"], fps.get("grey", 0)))
                if not args.no_depth and "depth" in snap:
                    lo, hi = DEPTH_RANGES[depth_range]
                    cv2.imshow("Insight - Depth",
                               render_depth(snap["depth"], fps.get("depth", 0), lo, hi))

                key = cv2.waitKey(1) & 0xFF
                if key in (ord("q"), 27):
                    break
                if key == ord("d"):
                    depth_range = (depth_range + 1) % len(DEPTH_RANGES)
                    print("depth range ->", DEPTH_RANGES[depth_range], "mm")
                if key == ord("s"):
                    os.makedirs("snapshots", exist_ok=True)
                    stamp = time.strftime("%Y%m%d-%H%M%S")
                    for name, frame in snap.items():
                        if name == "rgb":
                            cv2.imwrite(f"snapshots/{stamp}-rgb.png", frame.decode())
                        elif name == "grey":
                            cv2.imwrite(f"snapshots/{stamp}-stereo.png", frame.array)
                        elif name == "depth":
                            cv2.imwrite(f"snapshots/{stamp}-depth.png", frame.array[:DEPTH_ROWS])
                    print(f"saved snapshots/{stamp}-*.png")
        except KeyboardInterrupt:
            pass
        finally:
            cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
