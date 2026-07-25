"""Environment check for the Insight camera: ``pyinsight-check-env``.

Answers the question you actually have when nothing works: is the library there,
is the device enumerated, and may this user read it? Each check prints its own
verdict, and the exit code is non-zero if anything required is missing, so it can
gate a setup script.
"""
import argparse
import glob
import json
import os
import subprocess
import sys
import urllib.request

VENDOR_ID = "3652"
PRODUCT_ID = "0104"
DEVICE_URL = "http://169.254.10.1"

OK, WARN, BAD = "\033[32m OK \033[0m", "\033[33mWARN\033[0m", "\033[31mFAIL\033[0m"


def _line(status, label, detail=""):
    print(f"[{status}] {label:<28} {detail}")


def check_library() -> bool:
    from . import _ffi
    try:
        path = _ffi.find_library()
    except OSError as e:
        _line(BAD, "libinsight9.so", str(e).splitlines()[0])
        return False
    _line(OK, "libinsight9.so", path)
    try:
        _ffi.load()
        _line(OK, "library loads", "all symbols bound")
    except OSError as e:
        _line(BAD, "library loads", str(e))
        return False
    return True


def check_usb() -> bool:
    try:
        out = subprocess.run(["lsusb"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError) as e:
        _line(WARN, "USB device", f"lsusb unavailable: {e}")
        return True                                   # not fatal on its own
    hit = [l for l in out.splitlines() if f"{VENDOR_ID}:{PRODUCT_ID}" in l]
    if not hit:
        _line(BAD, "USB device", f"no {VENDOR_ID}:{PRODUCT_ID} on the bus - is it plugged in?")
        return False
    _line(OK, "USB device", hit[0].strip())
    return True


def _owner_mode(path):
    st = os.stat(path)
    try:
        import grp
        group = grp.getgrgid(st.st_gid).gr_name
    except (KeyError, ImportError):
        group = str(st.st_gid)
    return group, oct(st.st_mode & 0o777)[2:]


def _nodes_for_device(pattern, sysfs_class):
    """Video/hidraw nodes whose USB parent carries our VID:PID."""
    found = []
    for node in sorted(glob.glob(pattern)):
        name = os.path.basename(node)
        uevent = f"/sys/class/{sysfs_class}/{name}/device/uevent"
        try:
            with open(uevent) as fh:
                blob = fh.read()
        except OSError:
            continue
        if VENDOR_ID.upper() in blob.upper() or _walks_to_vid(node, sysfs_class):
            found.append(node)
    return found


def _walks_to_vid(node, sysfs_class):
    """Follow the sysfs chain up to the USB device and match idVendor."""
    path = os.path.realpath(f"/sys/class/{sysfs_class}/{os.path.basename(node)}/device")
    while path and path != "/":
        try:
            with open(os.path.join(path, "idVendor")) as fh:
                return fh.read().strip().lower() == VENDOR_ID.lower()
        except OSError:
            path = os.path.dirname(path)
    return False


def check_nodes(hidraw_detail: bool) -> bool:
    ok = True

    video = _nodes_for_device("/dev/video*", "video4linux")
    if len(video) < 3:
        _line(BAD, "video nodes", f"found {len(video)}, need >= 3 "
                                  "(is the slide switch on UVC, i.e. showing red?)")
        ok = False
    else:
        _line(OK, "video nodes", " ".join(video))

    hid = _nodes_for_device("/dev/hidraw*", "hidraw")
    if len(hid) < 2:
        _line(BAD, "hidraw nodes", f"found {len(hid)}, need >= 2 (IMU + VIO)")
        ok = False
    else:
        _line(OK, "hidraw nodes", " ".join(hid))

    blocked_groups = set()
    for node in video + hid:
        readable = os.access(node, os.R_OK) and os.access(node, os.W_OK)
        group, mode = _owner_mode(node)
        detail = f"{node} group={group} mode={mode}"
        if readable:
            if hidraw_detail:
                _line(OK, "permission", detail)
        else:
            _line(BAD, "permission", detail)
            blocked_groups.add(group)
            ok = False

    if blocked_groups:
        _print_permission_fix(blocked_groups)
    elif not hidraw_detail:
        _line(OK, "permissions", f"all {len(video) + len(hid)} nodes readable and writable")
    return ok


def _print_permission_fix(groups) -> None:
    """Print a udev rule and usermod line that actually match this camera.

    Worth spelling out rather than saying "fix your permissions": the rule has to
    key on VID/PID, and it has to cover video4linux as well as hidraw. A rule
    matching only hidraw leaves the SDK unable to open /dev/video*, and one
    matching on ATTRS{product} matches nothing at all, because the product string
    is shared across the whole Insight series rather than naming a model.
    """
    print()
    print("  To grant access, install a udev rule keyed on this camera's VID:PID")
    print(f"  and join the group(s) it assigns ({', '.join(sorted(groups))}):")
    print()
    print("    sudo tee /etc/udev/rules.d/99-insight.rules >/dev/null <<'EOF'")
    print(f'    SUBSYSTEM=="hidraw",      ATTRS{{idVendor}}=="{VENDOR_ID}", '
          f'ATTRS{{idProduct}}=="{PRODUCT_ID}", MODE="0660", GROUP="plugdev"')
    print(f'    SUBSYSTEM=="video4linux", ATTRS{{idVendor}}=="{VENDOR_ID}", '
          f'ATTRS{{idProduct}}=="{PRODUCT_ID}", MODE="0660", GROUP="video"')
    print("    EOF")
    print('    sudo usermod -aG plugdev,video "$USER"')
    print("    sudo udevadm control --reload-rules && sudo udevadm trigger")
    print()
    print("  Then log out and back in - group membership only applies to new")
    print("  sessions - replug the camera, and run this check again.")


def check_device_http() -> bool:
    """Firmware version over the USB network link. Informational only."""
    try:
        with urllib.request.urlopen(f"{DEVICE_URL}/api/ota/device-versions", timeout=4) as r:
            versions = json.loads(r.read().decode())
        with urllib.request.urlopen(f"{DEVICE_URL}/api/ota/product-names", timeout=4) as r:
            product = (json.loads(r.read().decode()).get("data") or ["?"])[0]
    except Exception as e:
        _line(WARN, "device web API", f"unreachable ({type(e).__name__}) - fine if you "
                                      "only use UVC and the link is down")
        return True
    _line(OK, "device web API", f"{product}  firmware={versions.get('firewareVersion')} "
                                f"software={versions.get('softwareVersion')}")
    return True


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Check the Insight camera environment.")
    ap.add_argument("--hidraw", action="store_true",
                    help="list every device node and its permissions individually")
    args = ap.parse_args(argv)

    results = [
        check_library(),
        check_usb(),
        check_nodes(args.hidraw),
        check_device_http(),
    ]
    print()
    if all(results):
        print("All checks passed.")
        return 0
    print("Some checks failed - see the FAIL lines above.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
