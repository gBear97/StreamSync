"""Unit tests for screencap.py (runs on every OS with mocked GDI calls)."""

import ctypes
import sys

import numpy as np

import screencap


_UNSET = object()


def _install_gdi(buf, fail_at=None, bad_select=_UNSET):
    """Install fake Win32 GDI hooks into screencap and record call order."""
    calls = []
    saved = {k: getattr(screencap, k, None) for k in (
        "_GetDC", "_ReleaseDC", "_CreateCompatibleDC", "_DeleteDC",
        "_CreateDIBSection", "_SelectObject", "_DeleteObject",
        "_BitBlt", "_GdiFlush")}
    buf_addr = ctypes.addressof(buf)

    def get_dc(hwnd):
        calls.append(("GetDC", hwnd))
        return 0 if fail_at == "GetDC" else 101

    def release_dc(hwnd, dc):
        calls.append(("ReleaseDC", hwnd, dc))
        return 1

    def create_dc(dc):
        calls.append(("CreateCompatibleDC", dc))
        return 0 if fail_at == "CreateCompatibleDC" else 202

    def delete_dc(dc):
        calls.append(("DeleteDC", dc))
        return 1

    def create_dib(dc, bmi_p, usage, bits_p, section, offset):
        calls.append(("CreateDIBSection", dc, usage))
        if fail_at == "CreateDIBSection_null":
            bits_p._obj.value = None
            return 0
        if fail_at == "CreateDIBSection_nobits":
            bits_p._obj.value = None
            return 303  # non-null handle with null bits -> must be freed!
        bits_p._obj.value = buf_addr
        return 303

    def select_obj(dc, obj):
        calls.append(("SelectObject", dc, obj))
        if bad_select is not _UNSET and obj == 303:
            return bad_select
        return 404

    def delete_obj(obj):
        calls.append(("DeleteObject", obj))
        return 1

    def bitblt(dst, dx, dy, w, h, src, sx, sy, rop):
        calls.append(("BitBlt", dst, dx, dy, w, h, src, sx, sy, rop))
        return 0 if fail_at == "BitBlt" else 1

    def gdi_flush():
        calls.append(("GdiFlush",))
        return 1

    screencap._GetDC = get_dc
    screencap._ReleaseDC = release_dc
    screencap._CreateCompatibleDC = create_dc
    screencap._DeleteDC = delete_dc
    screencap._CreateDIBSection = create_dib
    screencap._SelectObject = select_obj
    screencap._DeleteObject = delete_obj
    screencap._BitBlt = bitblt
    screencap._GdiFlush = gdi_flush

    class _FakeSys:
        platform = "win32"

    real_sys = screencap.sys
    screencap.sys = _FakeSys()

    def restore():
        screencap.sys = real_sys
        for k, v in saved.items():
            if v is None and hasattr(screencap, k):
                delattr(screencap, k)
            elif v is not None:
                setattr(screencap, k, v)

    return calls, restore


def test_non_windows_guard():
    real_sys = screencap.sys

    class _MacSys:
        platform = "darwin"

    screencap.sys = _MacSys()
    try:
        try:
            screencap.grab((0, 0, 100, 100), 0.1)
            raise AssertionError("grab() succeeded off Windows")
        except OSError as e:
            assert "Windows" in str(e), e
    finally:
        screencap.sys = real_sys
    print("screencap: non-Windows guard raises OSError")


def test_tiny_rect_raises():
    buf = (ctypes.c_uint8 * 16)()
    calls, restore = _install_gdi(buf)
    try:
        for rect in ((0, 0, 0, 100), (0, 0, 100, 0), (10, 20, 0, 0), (0, 0, -5, 10)):
            try:
                screencap.grab(rect, 0.1)
                raise AssertionError(f"tiny rect {rect} was accepted")
            except ValueError:
                pass
        assert not calls, calls
    finally:
        restore()
    print("screencap: tiny/zero rects raise ValueError before touching GDI")


def test_downsample_and_crop():
    # 321x181 with width=160 -> factor f=2, cropped to 320x180 -> output 90x160
    cw, ch = 320, 180
    raw = np.zeros((ch, cw, 4), dtype=np.uint8)
    # Fill each 2x2 block of the green channel (channel 1) with known values
    # and fill B/R channels with noise to confirm only green is averaged.
    raw[:, :, 0] = 250
    raw[:, :, 2] = 123
    expected = np.empty((ch // 2, cw // 2), dtype=np.uint8)
    for r in range(ch // 2):
        for c in range(cw // 2):
            base = (r * 7 + c * 3) % 240
            raw[2 * r, 2 * c, 1] = base
            raw[2 * r, 2 * c + 1, 1] = base + 2
            raw[2 * r + 1, 2 * c, 1] = base + 4
            raw[2 * r + 1, 2 * c + 1, 1] = base + 6
            expected[r, c] = (4 * base + 12) // 4
    buf = (ctypes.c_uint8 * raw.size).from_buffer(raw)
    calls, restore = _install_gdi(buf)
    try:
        frames_seen = [0]

        def stop():
            frames_seen[0] += 1
            return frames_seen[0] > 2

        times, images = screencap.grab((15, 25, 321, 181), 5.0, width=160, stop=stop)
        assert len(times) == 2 and images.shape == (2, 90, 160), (len(times), images.shape)
        assert images.dtype == np.uint8
        assert np.array_equal(images[0], expected)
        assert np.array_equal(images[1], expected)
        blts = [c for c in calls if c[0] == "BitBlt"]
        assert len(blts) == 2
        assert blts[0] == ("BitBlt", 202, 0, 0, 320, 180, 101, 15, 25,
                           screencap.SRCCOPY | screencap.CAPTUREBLT), blts[0]
        # Clean reverse teardown
        assert calls[-4:] == [
            ("SelectObject", 202, 404),
            ("DeleteObject", 303),
            ("DeleteDC", 202),
            ("ReleaseDC", None, 101),
        ], calls[-6:]
    finally:
        restore()
    print("screencap: 321x181 -> 320x180 cropped, green 2x2 box-averaged to 90x160, clean teardown")


def test_gdi_cleanup_on_failure():
    buf = (ctypes.c_uint8 * (16 * 16 * 4))()

    # 1. GetDC fails -> nothing to release
    calls, restore = _install_gdi(buf, fail_at="GetDC")
    try:
        try:
            screencap.grab((0, 0, 16, 16), 0.1, width=16)
            raise AssertionError("GetDC failure did not raise")
        except OSError:
            pass
        assert calls == [("GetDC", None)], calls
    finally:
        restore()

    # 2. CreateCompatibleDC fails -> ReleaseDC only
    calls, restore = _install_gdi(buf, fail_at="CreateCompatibleDC")
    try:
        try:
            screencap.grab((0, 0, 16, 16), 0.1, width=16)
            raise AssertionError("CreateCompatibleDC failure did not raise")
        except OSError:
            pass
        assert calls == [("GetDC", None), ("CreateCompatibleDC", 101),
                         ("ReleaseDC", None, 101)], calls
    finally:
        restore()

    # 3a. CreateDIBSection returns NULL -> DeleteObject must NOT be called
    calls, restore = _install_gdi(buf, fail_at="CreateDIBSection_null")
    try:
        try:
            screencap.grab((0, 0, 16, 16), 0.1, width=16)
            raise AssertionError("CreateDIBSection null handle did not raise")
        except OSError:
            pass
        assert not any(c[0] in ("SelectObject", "DeleteObject") for c in calls), calls
        assert calls[-2:] == [("DeleteDC", 202), ("ReleaseDC", None, 101)], calls
    finally:
        restore()

    # 3b. CreateDIBSection returns dib != 0 with bits == NULL -> dib MUST be freed!
    calls, restore = _install_gdi(buf, fail_at="CreateDIBSection_nobits")
    try:
        try:
            screencap.grab((0, 0, 16, 16), 0.1, width=16)
            raise AssertionError("CreateDIBSection null bits did not raise")
        except OSError:
            pass
        assert ("DeleteObject", 303) in calls, calls
        assert ("DeleteDC", 202) in calls and ("ReleaseDC", None, 101) in calls, calls
        assert not any(c[0] == "SelectObject" for c in calls), calls
    finally:
        restore()

    # 4. SelectObject returns NULL or HGDI_ERROR -> do not restore invalid old, free dib/dc/screen
    for bad in (0, None, -1, screencap.HGDI_ERROR):
        calls, restore = _install_gdi(buf, bad_select=bad)
        try:
            try:
                screencap.grab((0, 0, 16, 16), 0.1, width=16)
                raise AssertionError(f"SelectObject={bad!r} did not raise")
            except OSError:
                pass
            selects = [c for c in calls if c[0] == "SelectObject"]
            assert len(selects) == 1, f"bad old={bad!r} was passed back to SelectObject: {calls}"
            assert calls[-3:] == [("DeleteObject", 303), ("DeleteDC", 202),
                                  ("ReleaseDC", None, 101)], calls
        finally:
            restore()

    # 5. BitBlt fails -> full cleanup including restoring old bitmap
    calls, restore = _install_gdi(buf, fail_at="BitBlt")
    try:
        try:
            screencap.grab((0, 0, 16, 16), 0.1, width=16)
            raise AssertionError("BitBlt failure did not raise")
        except OSError:
            pass
        assert calls[-4:] == [
            ("SelectObject", 202, 404),
            ("DeleteObject", 303),
            ("DeleteDC", 202),
            ("ReleaseDC", None, 101),
        ], calls
    finally:
        restore()

    # 6. stop() immediately True -> 0 frames captured -> raises OSError + full cleanup
    calls, restore = _install_gdi(buf)
    try:
        try:
            screencap.grab((0, 0, 16, 16), 1.0, width=16, stop=lambda: True)
            raise AssertionError("immediate stop() did not raise")
        except OSError:
            pass
        assert not any(c[0] == "BitBlt" for c in calls), calls
        assert calls[-4:] == [
            ("SelectObject", 202, 404),
            ("DeleteObject", 303),
            ("DeleteDC", 202),
            ("ReleaseDC", None, 101),
        ], calls
    finally:
        restore()

    print("screencap: GDI handle error checks and cleanup verified on every failure path")


def main():
    test_non_windows_guard()
    test_tiny_rect_raises()
    test_downsample_and_crop()
    test_gdi_cleanup_on_failure()
    print("SCREENCAP TEST PASSED")


if __name__ == "__main__":
    main()
