#!/usr/bin/env python3
"""Print per-second stream rates and the latest VIO pose. Ctrl-C to stop.

    python3 examples/live_stats.py [seconds]
"""
import collections
import sys
import threading
import time

from pyinsight import Insight

counts = collections.Counter()
latest = {}
lock = threading.Lock()


def on_image(frame):
    with lock:
        counts[frame.name] += 1
        latest[frame.name] = frame


def on_imu(sample):
    with lock:
        counts["imu"] += 1


def on_vio(pose):
    with lock:
        counts["vio"] += 1
        latest["vio"] = pose


def main():
    seconds = int(sys.argv[1]) if len(sys.argv) > 1 else 15

    with Insight() as cam:
        print(f"library      : {cam.library_path}")
        print(f"video devices: {[cam.video_device(i) for i in range(3)]}")
        for name, c in cam.calibration.items():
            print(f"calib {name:5s}: {c.width}x{c.height} fx={c.fx:.2f} cx={c.cx:.2f} cy={c.cy:.2f}")
        print()

        cam.on_image, cam.on_imu, cam.on_vio = on_image, on_imu, on_vio
        cam.start()

        try:
            for t in range(seconds):
                time.sleep(1)
                with lock:
                    c = dict(counts)
                    counts.clear()
                    pose = latest.get("vio")
                line = (f"t={t+1:3d}s  rgb={c.get('rgb',0):3d}  grey={c.get('grey',0):3d}  "
                        f"depth={c.get('depth',0):3d}  imu={c.get('imu',0):4d}  vio={c.get('vio',0):3d}")
                if pose:
                    x, y, z = pose.position
                    line += f"   pos=({x:+.3f} {y:+.3f} {z:+.3f})"
                print(line, flush=True)
        except KeyboardInterrupt:
            print("\ninterrupted")


if __name__ == "__main__":
    main()
