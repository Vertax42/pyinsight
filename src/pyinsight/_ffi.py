"""ctypes layer over libinsight9.so.

The library exports a plain C ABI, so ctypes binds to it directly with no build
step. Everything user-facing lives in pyinsight.camera; this module is only the
struct/prototype declarations.

All structs are `#pragma pack(push, 1)` on the C side, hence _pack_ = 1. The
sizes are asserted at import time against the values reported by the C compiler
for this exact header, so a future SDK that changes the layout fails loudly here
instead of silently returning garbage.
"""
import ctypes as C
import os
import glob

# --- struct sizes measured from the SDK headers (sizeof, gcc 13, x86-64) ---
_EXPECTED_SIZES = {
    "camera_params": 40,
    "camera_intrinsics": 241,
    "camera_extrinsics": 120,
    "camera_calib": 361,
    "insight9_config_t": 48,
}


class CameraParams(C.Structure):
    _pack_ = 1
    _fields_ = [
        ("cam_id", C.c_uint8),
        ("resolution", C.c_uint8),
        ("frame_rate", C.c_uint8),
        ("exposure_time", C.c_float),
        ("exposure_gain", C.c_float),
        ("auto_exposure", C.c_uint8),
        ("brightness", C.c_float),
        ("contrast", C.c_float),
        ("gamma_dark", C.c_float),
        ("hue", C.c_float),
        ("saturation", C.c_float),
        ("sharpness", C.c_uint8),
        ("auto_white_balance", C.c_uint8),
        ("white_balance", C.c_float),
        ("decimation", C.c_uint8),
        ("hardware_model", C.c_uint8),
    ]


class CameraIntrinsics(C.Structure):
    _pack_ = 1
    _fields_ = [
        ("sec", C.c_uint32),
        ("nsec", C.c_uint32),
        ("frame_id", C.c_char * 32),
        ("height", C.c_uint32),
        ("width", C.c_uint32),
        ("distortion_model", C.c_char * 32),
        ("d", C.c_float * 4),
        ("k", C.c_float * 9),
        ("r", C.c_float * 9),
        ("p", C.c_float * 12),
        ("binning_x", C.c_uint32),
        ("binning_y", C.c_uint32),
        ("roi_x_offset", C.c_uint32),
        ("roi_y_offset", C.c_uint32),
        ("roi_height", C.c_uint32),
        ("roi_width", C.c_uint32),
        ("roi_do_rectify", C.c_uint8),
    ]


class CameraExtrinsics(C.Structure):
    _pack_ = 1
    _fields_ = [
        ("parent_frame_id", C.c_char * 32),
        ("child_frame_id", C.c_char * 32),
        ("translation", C.c_double * 3),
        ("rotation", C.c_double * 4),
    ]


class CameraCalib(C.Structure):
    _pack_ = 1
    _fields_ = [("intrinsics", CameraIntrinsics), ("extrinsics", CameraExtrinsics)]


class VideoConfig(C.Structure):
    _pack_ = 1
    _fields_ = [
        ("width", C.c_int),
        ("height", C.c_int),
        ("fps", C.c_int),
        ("pixel_format", C.c_uint),
    ]


class InsightConfig(C.Structure):
    _pack_ = 1
    _fields_ = [
        ("rgb_config", VideoConfig),
        ("gray_config", VideoConfig),
        ("depth_config", VideoConfig),
    ]


_ACTUAL_SIZES = {
    "camera_params": C.sizeof(CameraParams),
    "camera_intrinsics": C.sizeof(CameraIntrinsics),
    "camera_extrinsics": C.sizeof(CameraExtrinsics),
    "camera_calib": C.sizeof(CameraCalib),
    "insight9_config_t": C.sizeof(InsightConfig),
}
for _name, _want in _EXPECTED_SIZES.items():
    _got = _ACTUAL_SIZES[_name]
    if _got != _want:
        raise ImportError(
            f"struct layout mismatch for {_name}: ctypes says {_got} bytes, "
            f"SDK header says {_want}. The SDK ABI changed; update pyinsight/_ffi.py."
        )

# --- callback prototypes ---
IMAGE_CB = C.CFUNCTYPE(
    None, C.c_int, C.POINTER(C.c_uint8), C.c_size_t, C.c_int, C.c_int,
    C.c_uint, C.c_uint64, C.c_uint64, C.c_void_p,
)
IMU_CB = C.CFUNCTYPE(
    None, C.c_float, C.c_float, C.c_float, C.c_float, C.c_float, C.c_float,
    C.c_uint64, C.c_void_p,
)
VIO_CB = C.CFUNCTYPE(
    None, C.c_float, C.c_float, C.c_float, C.c_float, C.c_float, C.c_float,
    C.c_float, C.c_uint64, C.c_void_p,
)

# V4L2 fourcc values the image callback reports in `format`.
V4L2_PIX_FMT_MJPEG = 0x47504A4D     # 'MJPG'
V4L2_PIX_FMT_GREY = 0x59455247      # 'GREY'
V4L2_PIX_FMT_Z16 = 0x2036315A       # 'Z16 ' (trailing space)

CALIB_CAM_LEFT, CALIB_CAM_RIGHT, CALIB_CAM_RGB = 0, 1, 2


def library_candidates(explicit=None):
    """Paths tried when locating libinsight9.so, most specific first.

    The copy vendored inside the package comes before any build tree, so an
    installed wheel resolves the same library no matter where it is run from.

    That also means a fresh `native/build` is NOT picked up automatically - it is
    only consulted when the vendored copy is missing. While iterating on the C++
    side, point $PYINSIGHT_LIB at your build output (it is checked first),
    or copy it over pyinsight/lib/libinsight9.so once you are happy with it.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    cands = []
    if explicit:
        cands.append(explicit)
    for var in ("PYINSIGHT_LIB", "INSIGHT_SDK_LIB"):   # latter kept for older setups
        if os.environ.get(var):
            cands.append(os.environ[var])
    cands.append(os.path.join(here, "lib", "libinsight9.so"))          # vendored
    for rel in ("../../native/build", "../../../native/build"):        # local rebuild
        cands += sorted(glob.glob(os.path.join(here, rel, "libinsight9.so*")), reverse=True)
    cands.append("libinsight9.so")                                     # system loader
    return cands


def find_library(explicit=None) -> str:
    """Return the path libinsight9.so would be loaded from, without loading it."""
    for c in library_candidates(explicit):
        if os.path.exists(c):
            return os.path.realpath(c)
    raise OSError(_not_found_message(library_candidates(explicit)))


def _not_found_message(cands) -> str:
    return (
        "libinsight9.so not found. It should ship inside the package at "
        "pyinsight/lib/; if you are running from a source checkout, rebuild it with "
        "`cd native && cmake -B build && cmake --build build`, or point "
        "$PYINSIGHT_LIB at an existing copy.\nTried: " + "\n  ".join(map(str, cands))
    )


def _find_library(explicit=None):
    cands = library_candidates(explicit)
    for c in cands:
        try:
            return C.CDLL(c), c
        except OSError:
            continue
    raise OSError(_not_found_message(cands))


def load(path=None):
    """Load the shared library and attach argtypes/restypes to every entry point."""
    lib, resolved = _find_library(path)
    P = C.POINTER

    sigs = {
        "insight9_receive_init": ([P(InsightConfig)], C.c_int),
        "insight9_receive_init_default": ([], C.c_int),
        "insight9_receive_start": ([], C.c_int),
        "insight9_receive_stop": ([], None),
        "insight9_receive_cleanup": ([], None),
        "insight9_receive_get_video_dev": ([C.c_int], C.c_char_p),
        "insight9_receive_start_camera": ([C.c_int], C.c_int),
        "insight9_receive_stop_camera": ([C.c_int], None),
        "insight9_receive_restart_camera": ([C.c_int], C.c_int),
        "insight9_receive_is_camera_running": ([C.c_int], C.c_int),
        "insight9_receive_register_image_callback": ([IMAGE_CB, C.c_void_p], None),
        "insight9_receive_register_imu_callback": ([IMU_CB, C.c_void_p], None),
        "insight9_receive_register_vio_callback": ([VIO_CB, C.c_void_p], None),
        "insight9_receive_set_camera_fps": ([C.c_int, C.c_int], C.c_int),
        "insight9_receive_set_active_camera": ([C.c_int], C.c_int),
        "insight9_receive_get_active_camera": ([P(C.c_int)], C.c_int),
        "insight9_receive_set_camera_params": ([P(CameraParams)], C.c_int),
        "insight9_receive_get_camera_params": ([P(CameraParams)], C.c_int),
        "insight9_receive_set_camera_params_for": ([C.c_int, P(CameraParams)], C.c_int),
        "insight9_receive_get_camera_params_for": ([C.c_int, P(CameraParams)], C.c_int),
        "insight9_receive_reset_camera_params": ([C.c_int], C.c_int),
        "insight9_receive_get_camera_calib": ([C.c_int, P(CameraCalib)], C.c_int),
        "insight9_receive_get_current_fps": ([P(C.c_int)], C.c_int),
        "insight9_receive_get_hardware_type": ([], C.c_char_p),
        "insight9_receive_align_depth_to_rgb": (
            [P(C.c_uint16), C.c_int, C.c_int, P(CameraCalib), P(CameraCalib),
             P(C.c_uint16), C.c_int, C.c_int],
            C.c_int,
        ),
    }
    for name, (args, res) in sigs.items():
        fn = getattr(lib, name, None)
        if fn is None:                      # older libs lack the calibration API
            continue
        fn.argtypes = args
        fn.restype = res
    return lib, resolved
