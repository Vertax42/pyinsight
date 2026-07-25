"""Turn the Insight's native portrait RGB into a conventional landscape view.

The RGB sensor only ever delivers MJPEG at 1088x1920 - one discrete V4L2 format,
confirmed in the USB descriptors themselves (bNumFrameDescriptors == 1), with no
alternative in ROS mode either. And it is genuinely portrait: the delivered image
spans 72 degrees horizontally against 104 degrees vertically. Anything shaped
like 640x480 or 1280x720 therefore has to be cropped out of that tall frame and
rescaled here, at the cost of vertical coverage - see effective_fov().

    from pyinsight.rgbview import to_landscape

    bgr = frame.decode()                      # (1920, 1088) h x w, portrait
    view = to_landscape(bgr)                  # (768, 1024) h x w, landscape 4:3

`bias` slides the crop window along the tall axis: 0.0 keeps the top of the
frame, 0.5 the middle (default), 1.0 the bottom. For a camera looking at a
person from below or above, biasing towards the head is usually what you want.
"""
import math
import cv2
import numpy as np

# The 1088-wide source crops natively to 1088x612 (16:9) and 1088x816 (4:3).
# The two "native" presets below sit just under those at 0.94x, so they cost
# almost no detail while landing on dimensions divisible by 32 - which is what
# CNN backbones (stride-32 downsampling) and video encoders want. Anything
# larger, 1280x720 included, is upsampling: more bytes and more compute for no
# extra information.
PRESETS = {
    # recommended defaults for this camera
    "native16x9": (1024, 576),      # 16:9, 0.94x of the 1088x612 native crop
    "native4x3": (1024, 768),       # 4:3,  0.94x of the 1088x816 native crop
    "xga": (1024, 768),             # alias of native4x3
    # conventional sizes, kept for interop
    "vga": (640, 480),
    "480p": (640, 480),
    "720p": (1280, 720),            # note: 1.18x upscale from native
    "1080p": (1920, 1080),
    "qvga": (320, 240),
    "nhd": (640, 360),
}


def crop_box(src_w: int, src_h: int, out_w: int, out_h: int, bias: float = 0.5):
    """Largest region of src with the aspect of out, positioned by `bias`.

    Returns (x, y, w, h). Only the long axis is slid by bias; the short axis is
    always fully used, so no horizontal field of view is thrown away.
    """
    want = out_w / out_h
    if src_w / src_h > want:
        # source is wider than target: full height, crop width
        h = src_h
        w = int(round(h * want))
        y = 0
        x = int(round((src_w - w) * min(max(bias, 0.0), 1.0)))
    else:
        # source is taller than target (the Insight case): full width, crop height
        w = src_w
        h = int(round(w / want))
        x = 0
        y = int(round((src_h - h) * min(max(bias, 0.0), 1.0)))
    return x, y, w, h


def to_landscape(bgr: np.ndarray, size="native4x3", bias: float = 0.5,
                 interpolation: int = None) -> np.ndarray:
    """Crop the portrait frame to `size`'s aspect ratio, then scale to `size`.

    size may be a (width, height) pair or a PRESETS key. It defaults to
    "native4x3" (1024x768): 4:3 keeps 57.2 degrees of vertical view against
    44.5 for 16:9, which matters more than the wider shape for anything that has
    to see a workspace and a gripper at once. Both native presets sit at 0.94x
    of their crop, so neither invents pixels the way 720p would.
    """
    if isinstance(size, str):
        size = PRESETS[size]
    out_w, out_h = size
    h, w = bgr.shape[:2]
    x, y, cw, ch = crop_box(w, h, out_w, out_h, bias)
    roi = bgr[y:y + ch, x:x + cw]
    if interpolation is None:
        interpolation = pick_interpolation(cw, out_w)
    return cv2.resize(roi, (out_w, out_h), interpolation=interpolation)


# Below this scale, resampling without a matched low-pass aliases badly, so the
# area average is the only safe choice. Above it the image is barely shrinking
# and INTER_AREA's box filter just softens - measured on this camera, 1088->1024
# (0.94x) loses about a third of its Laplacian energy to INTER_AREA while
# INTER_CUBIC holds source sharpness.
AREA_THRESHOLD = 0.75


def pick_interpolation(src_w: int, out_w: int) -> int:
    """Choose a cv2 interpolation flag from the scale factor.

    Strong downscale -> INTER_AREA (averages, so no aliasing).
    Mild downscale or upscale -> INTER_CUBIC (keeps detail INTER_AREA would blur
    and INTER_LINEAR would smear).
    """
    return cv2.INTER_AREA if (out_w / src_w) < AREA_THRESHOLD else cv2.INTER_CUBIC


# Field of view of the *delivered* RGB image, derived from the factory
# intrinsics (fx=748.56, fy=748.85, cx=540.77, cy=961.97 over 1088x1920):
#   horizontal 72.0 deg, vertical 104.1 deg, diagonal 111.7 deg.
#
# The datasheet's 86 x 161 (and 190 diagonal) describes the raw lens. The device
# ships an already-rectified image - distortion coefficients are all zero and
# P == K - and a 190-degree fisheye cannot be mapped onto a pinhole model
# without discarding the extreme angles, so what actually reaches you is the
# narrower figure above. Use these, not the datasheet, to reason about coverage.
FOV_H_RECTIFIED = 72.0
FOV_V_RECTIFIED = 104.1


# Factory intrinsics of the RGB camera over the full 1088x1920 frame, read off
# one Insight 7. Calibration is per-unit, so treat these as representative for
# planning coverage, not as exact for your camera - pass
# calib=Insight().calibration["rgb"] when the numbers have to be that camera's.
_RGB_INTRINSICS = dict(width=1088, height=1920,
                       fx=748.5554, fy=748.8509, cx=540.7714, cy=961.9669)


def effective_fov(size="native4x3", bias: float = 0.5, calib=None):
    """FOV kept by to_landscape, in degrees: (horizontal, vertical, diagonal).

    Projects the crop bounds through the pinhole model, so this is exact rather
    than a pixel-fraction estimate - the angle a pixel subtends falls off as
    arctan towards the edges, and scaling linearly understates a centred crop by
    more than ten degrees vertically on this sensor.
    """
    if isinstance(size, str):
        size = PRESETS[size]
    out_w, out_h = size

    if calib is not None:
        w, h = calib.width, calib.height
        fx, fy, cx, cy = calib.fx, calib.fy, calib.cx, calib.cy
    else:
        i = _RGB_INTRINSICS
        w, h, fx, fy, cx, cy = i["width"], i["height"], i["fx"], i["fy"], i["cx"], i["cy"]

    x, y, cw, ch = crop_box(w, h, out_w, out_h, bias)
    horiz = math.degrees(math.atan((cx - x) / fx) + math.atan((x + cw - cx) / fx))
    vert = math.degrees(math.atan((cy - y) / fy) + math.atan((y + ch - cy) / fy))
    diag = math.degrees(2 * math.atan(math.hypot(cw / 2 / fx, ch / 2 / fy)))
    return horiz, vert, diag
