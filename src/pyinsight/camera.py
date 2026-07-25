"""High-level Python interface to a LooperRobotics Insight camera.

The SDK pushes data from its own capture threads. Consumers usually want to pull,
so this module offers both:

Pull (what a robot control loop wants) - ``latest()`` returns a non-blocking
snapshot of the newest sample on every stream::

    from pyinsight import Insight

    with Insight(enable_imu=False) as cam:
        cam.start()
        snap = cam.latest()
        jpeg = snap.color.data              # raw MJPEG bytes, decode when you need to
        pose = (snap.vio.px, snap.vio.py, snap.vio.pz)

Push (lower latency, no polling) - assign callbacks before ``start()``::

    cam.on_image = lambda f: ...
    cam.on_vio = lambda p: ...

Every sample carries ``host_time_ns``, stamped the moment the callback fired, so
callers can reject stale data, and ``frame_index``, so they can tell a genuinely
new frame from a repeat of the cached one.

Two SDK quirks are handled here so callers never meet them:

1. Calibration is read during open(), before any stream is started, and cached.
   The calibration selectors move a 361-byte payload in 58-byte control chunks;
   issuing those while the three video streams are saturating the USB bus makes
   the transfer time out, and on some hosts that takes the xHCI controller down
   with it. get_calibration() after start() therefore serves the cache and never
   touches the device.

2. camera_params cannot be round-tripped: the device reports decimation == 0 but
   every setter range-checks it as 1..255 and rejects the whole struct. set_params
   clamps it, so read-modify-write works as you would expect.
"""
import ctypes as C
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

import numpy as np

from . import _ffi
from ._ffi import CameraCalib, CameraParams

RGB, GREY, DEPTH = 0, 1, 2
_CAM_NAMES = {RGB: "rgb", GREY: "grey", DEPTH: "depth"}
# Lower case on purpose: consumers compare against "mjpeg".
_FMT_NAMES = {
    _ffi.V4L2_PIX_FMT_MJPEG: "mjpeg",
    _ffi.V4L2_PIX_FMT_GREY: "grey",
    _ffi.V4L2_PIX_FMT_Z16: "z16",
}


class InsightError(RuntimeError):
    pass


# The native SDK can bring the UVC streams up exactly once per process. After
# insight9_receive_stop() - with or without a following cleanup() and re-init -
# the image capture threads never deliver another frame, while the HID streams
# (IMU and VIO) come back normally. Reproduced in plain C++ with no Python in the
# picture, so it is the SDK, not this binding; on the second round the SDK also
# prints a truncated device path, which suggests its path state does not survive
# teardown.
#
# The failure is silent and that is the dangerous part: a consumer that
# reconnects keeps receiving fresh VIO alongside an RGB frame frozen at whatever
# arrived before the restart. Rather than let that through, a second start()
# raises. Recovering the camera requires a new process.
_SDK_STARTED_IN_PROCESS = False


# --------------------------------------------------------------------------- samples


@dataclass(frozen=True)
class ColorFrame:
    """One RGB frame, left encoded.

    MJPEG is handed over as raw bytes rather than a decoded array: decoding costs
    several milliseconds and would run on the SDK's capture thread, where it would
    cost frames. Callers that want pixels call ``decode()``; callers that only
    forward or record the stream never pay for it.
    """
    data: bytes
    frame_index: int
    host_time_ns: int
    device_time_us: int
    width: int
    height: int
    pixel_format: str = "mjpeg"

    name = "rgb"

    def decode(self):
        """Decode to a BGR array via OpenCV."""
        import cv2
        return cv2.imdecode(np.frombuffer(self.data, dtype=np.uint8), cv2.IMREAD_COLOR)


@dataclass(frozen=True)
class ImageFrame:
    """One raw (already unpacked) image: the stereo pair or the depth map."""
    array: np.ndarray
    frame_index: int
    host_time_ns: int
    device_time_us: int
    width: int
    height: int
    pixel_format: str

    @property
    def name(self) -> str:
        return "depth" if self.pixel_format == "z16" else "grey"


@dataclass(frozen=True)
class ImuSample:
    ax: float
    ay: float
    az: float
    gx: float
    gy: float
    gz: float
    host_time_ns: int
    device_time_us: int

    @property
    def accel(self):
        return (self.ax, self.ay, self.az)

    @property
    def gyro(self):
        return (self.gx, self.gy, self.gz)


@dataclass(frozen=True)
class VioSample:
    px: float
    py: float
    pz: float
    qx: float
    qy: float
    qz: float
    qw: float
    host_time_ns: int
    device_time_us: int

    @property
    def position(self):
        return (self.px, self.py, self.pz)

    @property
    def orientation(self):
        """Quaternion as (x, y, z, w)."""
        return (self.qx, self.qy, self.qz, self.qw)


@dataclass(frozen=True)
class Snapshot:
    """Newest sample on each stream. Any field is None until that stream delivers."""
    color: Optional[ColorFrame] = None
    grey: Optional[ImageFrame] = None
    depth: Optional[ImageFrame] = None
    imu: Optional[ImuSample] = None
    vio: Optional[VioSample] = None


# Kept so the older push-style examples keep working.
Frame = ImageFrame


@dataclass
class Calibration:
    """Factory intrinsics + extrinsics for one camera, as plain Python data."""
    frame_id: str
    width: int
    height: int
    distortion_model: str
    d: np.ndarray
    k: np.ndarray             # 3x3
    r: np.ndarray             # 3x3
    p: np.ndarray             # 3x4
    parent_frame_id: str
    child_frame_id: str
    translation: np.ndarray   # x, y, z (m)
    rotation: np.ndarray      # quaternion x, y, z, w
    _raw: CameraCalib = field(repr=False, default=None)

    @property
    def fx(self): return float(self.k[0, 0])
    @property
    def fy(self): return float(self.k[1, 1])
    @property
    def cx(self): return float(self.k[0, 2])
    @property
    def cy(self): return float(self.k[1, 2])

    @classmethod
    def _from_c(cls, c: CameraCalib) -> "Calibration":
        i, e = c.intrinsics, c.extrinsics
        return cls(
            frame_id=i.frame_id.decode(errors="replace"),
            width=i.width, height=i.height,
            distortion_model=i.distortion_model.decode(errors="replace"),
            d=np.array(i.d, dtype=np.float32),
            k=np.array(i.k, dtype=np.float32).reshape(3, 3),
            r=np.array(i.r, dtype=np.float32).reshape(3, 3),
            p=np.array(i.p, dtype=np.float32).reshape(3, 4),
            parent_frame_id=e.parent_frame_id.decode(errors="replace"),
            child_frame_id=e.child_frame_id.decode(errors="replace"),
            translation=np.array(e.translation, dtype=np.float64),
            rotation=np.array(e.rotation, dtype=np.float64),
            _raw=c,
        )


# --------------------------------------------------------------------------- camera


class Insight:
    """Owns the native SDK for one camera.

    Args:
        library_path: explicit libinsight9.so to load. Defaults to the copy
            vendored in this package.
        enable_images / enable_imu / enable_vio: register only the callbacks you
            need. A disabled stream still runs on the device but costs nothing on
            the Python side.
        read_calibration: read and cache the factory calibration during open().
            Leave this on unless you know the firmware lacks the selectors -
            see the module docstring for why it cannot be done later.
        open_now: set False to construct without touching the device.
    """

    def __init__(self, library_path: Optional[str] = None, *,
                 enable_images: bool = True, enable_imu: bool = True,
                 enable_vio: bool = True, read_calibration: bool = True,
                 open_now: bool = True):
        self._lib, self.library_path = _ffi.load(library_path)
        self.enable_images = enable_images
        self.enable_imu = enable_imu
        self.enable_vio = enable_vio

        self._opened = False
        self._started = False
        self._calib = {}
        self._lock = threading.Lock()

        # Latest-value cache behind _lock, feeding latest().
        self._color: Optional[ColorFrame] = None
        self._grey: Optional[ImageFrame] = None
        self._depth: Optional[ImageFrame] = None
        self._imu: Optional[ImuSample] = None
        self._vio: Optional[VioSample] = None
        self._counts = {RGB: 0, GREY: 0, DEPTH: 0, "imu": 0, "vio": 0}

        # Optional push hooks. Called from SDK capture threads, so keep them
        # short - blocking here drops frames.
        self.on_image: Optional[Callable[[object], None]] = None
        self.on_imu: Optional[Callable[[ImuSample], None]] = None
        self.on_vio: Optional[Callable[[VioSample], None]] = None

        # ctypes trampolines must outlive the C library's reference to them,
        # otherwise they are garbage collected and the SDK calls freed memory.
        self._c_image = _ffi.IMAGE_CB(self._image_trampoline)
        self._c_imu = _ffi.IMU_CB(self._imu_trampoline)
        self._c_vio = _ffi.VIO_CB(self._vio_trampoline)

        if open_now:
            self.open(read_calibration=read_calibration)

    # ---------------- lifecycle ----------------
    def open(self, read_calibration: bool = True):
        if self._opened:
            return
        if self._lib.insight9_receive_init_default() != 0:
            raise InsightError(
                "SDK init failed. Check the camera is connected (lsusb | grep 3652), that it "
                "is in UVC mode (the slide switch on top shows red), that it exposes at least "
                "3 video nodes and 2 hidraw nodes, and that you can read/write /dev/video* and "
                "/dev/hidraw* (groups video and plugdev)."
            )
        self._opened = True
        if read_calibration:
            self._read_calibration_now()

        if self.enable_images:
            self._lib.insight9_receive_register_image_callback(self._c_image, None)
        if self.enable_imu:
            self._lib.insight9_receive_register_imu_callback(self._c_imu, None)
        if self.enable_vio:
            self._lib.insight9_receive_register_vio_callback(self._c_vio, None)

    def _read_calibration_now(self):
        """Read all three calibrations while the streams are still idle."""
        if not hasattr(self._lib, "insight9_receive_get_camera_calib"):
            return                              # older lib without the API
        for idx, name in ((_ffi.CALIB_CAM_LEFT, "left"),
                          (_ffi.CALIB_CAM_RIGHT, "right"),
                          (_ffi.CALIB_CAM_RGB, "rgb")):
            c = CameraCalib()
            if self._lib.insight9_receive_get_camera_calib(idx, C.byref(c)) == 0:
                self._calib[name] = Calibration._from_c(c)

    def start(self, allow_restart: bool = False):
        """Bring the streams up. Once per process - see _SDK_STARTED_IN_PROCESS.

        Args:
            allow_restart: attempt a second start anyway. The image streams will
                almost certainly stay dead while VIO keeps updating, so only set
                this if you are testing the SDK's behaviour rather than relying
                on the frames.
        """
        global _SDK_STARTED_IN_PROCESS
        if not self._opened:
            self.open()
        if self._started:
            return
        if _SDK_STARTED_IN_PROCESS and not allow_restart:
            raise InsightError(
                "the Insight SDK has already been started in this process, and it cannot "
                "bring the image streams back up a second time - you would get live VIO "
                "alongside a frozen RGB frame. Restart the process to reacquire the camera. "
                "Pass allow_restart=True to override."
            )
        if self._lib.insight9_receive_start() != 0:
            raise InsightError("SDK start failed")
        self._started = True
        _SDK_STARTED_IN_PROCESS = True

    def stop(self):
        if self._started:
            self._lib.insight9_receive_stop()
            self._started = False

    def close(self):
        self.stop()
        if self._opened:
            self._lib.insight9_receive_cleanup()
            self._opened = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    @property
    def is_open(self) -> bool:
        return self._opened

    @property
    def is_running(self) -> bool:
        return self._started

    # ---------------- pull API ----------------
    def latest(self) -> Snapshot:
        """Newest sample per stream. Never blocks and never waits for a new frame."""
        with self._lock:
            return Snapshot(color=self._color, grey=self._grey, depth=self._depth,
                            imu=self._imu, vio=self._vio)

    def wait_for(self, timeout_s: float = 5.0, need=("color", "vio")) -> Snapshot:
        """Poll latest() until the named streams have all delivered, or time out."""
        deadline = time.monotonic() + timeout_s
        while True:
            snap = self.latest()
            missing = [n for n in need if getattr(snap, n) is None]
            if not missing:
                return snap
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"no sample on {', '.join(missing)} within {timeout_s:.1f}s. "
                    "Is start() called, and is the device streaming?"
                )
            time.sleep(0.01)

    # ---------------- callbacks ----------------
    def _image_trampoline(self, cam, data, size, w, h, fmt, ts, ts_right, _ud):
        try:
            now = time.time_ns()
            fmt_name = _FMT_NAMES.get(fmt, f"0x{fmt:08x}")
            # The SDK reuses this buffer once we return, so copy before handing
            # anything to Python.
            buf = C.string_at(data, size)

            with self._lock:
                self._counts[cam] = self._counts.get(cam, 0) + 1
                index = self._counts[cam]

            if fmt_name == "mjpeg":
                frame = ColorFrame(data=buf, frame_index=index, host_time_ns=now,
                                   device_time_us=ts, width=w, height=h)
                with self._lock:
                    self._color = frame
            else:
                dtype = "<u2" if fmt_name == "z16" else np.uint8
                arr = np.frombuffer(buf, dtype=dtype).reshape(h, w)
                frame = ImageFrame(array=arr, frame_index=index, host_time_ns=now,
                                   device_time_us=ts, width=w, height=h,
                                   pixel_format=fmt_name)
                with self._lock:
                    if cam == DEPTH:
                        self._depth = frame
                    else:
                        self._grey = frame

            cb = self.on_image
            if cb is not None:
                cb(frame)
        except Exception:
            import traceback
            traceback.print_exc()

    def _imu_trampoline(self, ax, ay, az, gx, gy, gz, ts, _ud):
        try:
            sample = ImuSample(ax, ay, az, gx, gy, gz, time.time_ns(), ts)
            with self._lock:
                self._imu = sample
                self._counts["imu"] += 1
            cb = self.on_imu
            if cb is not None:
                cb(sample)
        except Exception:
            import traceback
            traceback.print_exc()

    def _vio_trampoline(self, px, py, pz, qx, qy, qz, qw, ts, _ud):
        try:
            sample = VioSample(px, py, pz, qx, qy, qz, qw, time.time_ns(), ts)
            with self._lock:
                self._vio = sample
                self._counts["vio"] += 1
            cb = self.on_vio
            if cb is not None:
                cb(sample)
        except Exception:
            import traceback
            traceback.print_exc()

    # ---------------- calibration ----------------
    @property
    def calibration(self) -> dict:
        """Cached factory calibration, keyed 'left' / 'right' / 'rgb'."""
        return dict(self._calib)

    def align_depth_to_rgb(self, depth: np.ndarray) -> np.ndarray:
        """Warp a depth image (registered to LEFT) onto the RGB image plane."""
        left, rgb = self._calib.get("left"), self._calib.get("rgb")
        if left is None or rgb is None:
            raise InsightError("calibration unavailable; cannot align")
        d = np.ascontiguousarray(depth, dtype="<u2")
        out = np.zeros((rgb.height, rgb.width), dtype="<u2")
        rc = self._lib.insight9_receive_align_depth_to_rgb(
            d.ctypes.data_as(C.POINTER(C.c_uint16)), d.shape[1], d.shape[0],
            C.byref(left._raw), C.byref(rgb._raw),
            out.ctypes.data_as(C.POINTER(C.c_uint16)), rgb.width, rgb.height,
        )
        if rc != 0:
            raise InsightError("align_depth_to_rgb failed (invalid arguments)")
        return out

    # ---------------- camera parameters ----------------
    def get_params(self, cam: int = RGB) -> CameraParams:
        p = CameraParams()
        if self._lib.insight9_receive_get_camera_params_for(cam, C.byref(p)) != 0:
            raise InsightError(f"failed to read params for cam {cam}")
        return p

    def set_params(self, cam: int, params: CameraParams = None, **kwargs):
        """Set parameters, read-modify-write style::

            cam.set_params(RGB, exposure_time=0.008, exposure_gain=6.0)
        """
        p = params if params is not None else self.get_params(cam)
        for key, value in kwargs.items():
            if not hasattr(p, key):
                raise AttributeError(f"camera_params has no field {key!r}")
            setattr(p, key, value)
        # The device reports 0 here but the setter demands 1..255; without this
        # every read-modify-write would be rejected outright.
        if p.decimation == 0:
            p.decimation = 1
        if self._lib.insight9_receive_set_camera_params_for(cam, C.byref(p)) != 0:
            raise InsightError(
                f"failed to set params for cam {cam} (value out of range, or XU busy)"
            )
        return self.get_params(cam)

    # ---------------- misc ----------------
    @property
    def hardware_type(self) -> str:
        """SDK's model string. Unreliable: firmware leaves hardware_model at 0,
        so an Insight 7 reports 'Insight 9'. Prefer the device HTTP API
        (GET /api/ota/product-names) when the model actually matters."""
        s = self._lib.insight9_receive_get_hardware_type()
        return s.decode(errors="replace") if s else "unknown"

    def video_device(self, cam: int) -> str:
        s = self._lib.insight9_receive_get_video_dev(cam)
        return s.decode(errors="replace") if s else ""

    @property
    def current_fps(self) -> int:
        v = C.c_int(0)
        if self._lib.insight9_receive_get_current_fps(C.byref(v)) != 0:
            raise InsightError("failed to read current fps")
        return v.value


# LeRobot's adapter class is also called InsightCamera; keeping this alias means
# both names resolve, but prefer `Insight` here so the two never read ambiguously
# in the same file.
InsightCamera = Insight
