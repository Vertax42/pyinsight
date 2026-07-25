"""Python bindings for the LooperRobotics Insight series spatial AI cameras.

Binds to the vendor's libinsight9.so through ctypes. The `insight9` in that
filename is the vendor's; the library and this package serve the whole Insight
series - developed and verified against an Insight 7 on firmware 2.1.2, which
the device itself reports as `insight7` via GET /api/ota/product-names.
"""
from ._ffi import find_library, library_candidates
from .camera import (
    DEPTH,
    GREY,
    RGB,
    Calibration,
    ColorFrame,
    Frame,
    ImageFrame,
    ImuSample,
    Insight,
    InsightCamera,
    InsightError,
    Snapshot,
    VioSample,
)

__all__ = [
    "Insight", "InsightCamera", "InsightError",
    "Snapshot", "ColorFrame", "ImageFrame", "Frame", "ImuSample", "VioSample",
    "Calibration", "find_library", "library_candidates",
    "RGB", "GREY", "DEPTH",
]
__version__ = "0.1.0"
